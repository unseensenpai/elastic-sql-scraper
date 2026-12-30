# APM N+1 Detector

[![tests](https://github.com/unseensenpai/elastic-sql-scraper/actions/workflows/tests.yml/badge.svg)](https://github.com/unseensenpai/elastic-sql-scraper/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

Finds **real N+1 query problems** in Elastic APM data: endpoints running SQL inside a loop, endpoints that need eager loading, endpoints doing hundreds of round-trips because of lazy loading.

*[Türkçe sürüm aşağıda](#türkçe)*

## The problem

Most APM analysis measures *volume*, not *inefficiency*. A list of "endpoints spending the most total SQL time" is really a popularity ranking — a healthy endpoint that gets called a lot always sits at the top.

| Endpoint | Calls | Total waste | Waste % |
|---|---:|---:|---:|
| `Orders/GetActiveOrders` | 459 | 9,150 ms | **0%** |
| `Inventory/GetRemainingStock` | 36 | 7,233 ms | **64%** |

Their total waste is comparable. But the first one is healthy, just heavily used. The second spends two-thirds of its runtime on repeated queries — that is the one to fix.

## The method

N+1 means the same SQL template repeats **within a single transaction**. The same query repeating across different transactions is normal; it only means the endpoint was called many times. Tools that miss this distinction report a healthy endpoint called 1500 times as "a query repeated 1500 times".

Waste per call:

```
waste_ms = Σ_template  (n − 1) × median(that template's durations)
```

`n` is the repeat count inside that transaction. One query is legitimate, the rest is waste. The median is used so a single slow outlier cannot inflate the total.

Two lenses per endpoint:

- **`total_waste_ms`** — what to fix for the largest gain
- **`waste_pct`** = `median_waste / median_duration` — which endpoint is the most wasteful

## Setup

```bash
pip install -r requirements.txt
cp config.example.json config.json
```

| Key | Description |
|---|---|
| `elastic_url` | Elasticsearch address |
| `target_services` | List of `service.name` values to analyze |
| `batch_size` | Scroll page size (10000 is reasonable) |
| `lookback_minutes` | Last N minutes (`1440` = 24 hours) |
| `start_time` | Alternative: everything after this instant. ISO with timezone (`2026-07-08T11:29:00+03:00`). Overrides `lookback_minutes` |
| `max_docs` | Safety valve. `null` = unlimited |
| `min_calls` | Endpoints called fewer times produce no statistics |

> APM stores `@timestamp` in UTC. `lookback_minutes` adds the local offset automatically. When writing `start_time` by hand, include an offset (`+03:00`) or use UTC (`...Z`).

## Usage

```bash
python scraper.py    # scrape Elastic → <service>_<date>_apm_report.json
python report.py     # JSON → markdown + console summary
```

Raw spans are never written to disk; they are consumed as a stream. 1.1 million spans in, a ~500 KB report out.

## The report

**1. Priority** — ranked by `total_waste_ms`.

```
 waste(ms) |  calls |  repeat | waste% | endpoint
     9,150 |    459 |    2/15 |     0% | POST Orders/GetActiveOrders
     7,233 |     36 |    5/12 |    64% | POST Inventory/GetRemainingStock
```

The `repeat` column is `median/max`. `2/15` means a typical call repeats a query twice, the worst call fifteen times. A low median with a high max signals a **data-dependent N+1**: query count grows with the data.

**2. Inefficiency** — ranked by `waste_pct`. How much of the runtime is wasted.

**3. Evidence** — SQL dump of the worst transaction. Ranked by inefficiency rather than total waste, so a heavily-called but waste-free endpoint does not take up space here.

```
POST Inventory/GetRemainingStock  (64% waste)
  tx=fc4b8037048699ad  trace=a3f9...  (max 12 repeats)
     10x   94.30ms/query  =  948ms
         select count(*) from ("ORDER_LINE" N0 inner join "ORDER" N1 on ...
```

Open the `trace` value in Kibana to see the full waterfall.

**4. Truncated** — APM agents cap the number of spans per transaction (`transaction_max_spans`, default 500). Endpoints that hit the cap have a worse real N+1 than reported. The cap is inferred from the data: if more than one transaction stops at exactly the same span count, that is a cap.

### Reading the findings

The pattern in the evidence tells you the fix:

| Pattern | Meaning | Fix |
|---|---|---|
| Single-parameter `IN`, 0.2–0.5 ms, reference table (`CURRENCY`, `LANGUAGE`) | Lookup table lazy-loaded | Cache |
| Same relation table 10+ times | Collection lazy-loaded | Eager load / `Include` |
| Heavy `count(*)` or JOIN, 50 ms+ | Query sits inside a loop | Hoist the query out |

Single-parameter `IN` templates are tagged `[single-param IN]` — the signature of an ORM loading one object at a time.

## Compatibility

The code reads no agent-specific fields. Everything it uses (`processor.event`, `transaction.id`, `span.db.statement`, `span.duration.us`) is a standard ECS field emitted by every APM agent.

The one exception is SQL parameter normalization. `analyzer.py` assumes the `@p0`, `@p1` form, which is the **.NET** signature (ADO.NET, Entity Framework, XPO). On other runtimes:

| Agent | Parameters | Status |
|---|---|---|
| .NET | `@p0`, `@p1` | Full support |
| Java (JDBC, Hibernate) | `?` | N+1 still found; `[single-param IN]` tag stays silent |
| Node (pg) | `$1`, `$2` | Same |
| Python (psycopg2) | `%s` | Same |

For other agents, adapt `_IN_PARAMS_RE` and `_SINGLE_IN_RE` in `analyzer.py`. Repeat counting and the `waste_ms` calculation are independent of parameter syntax.

## Layout

```
scraper.py    Elastic scroll → streams spans into analyzer → report JSON
analyzer.py   normalization + transaction aggregation + waste calculation
report.py     JSON → markdown + console
backfill.py   runs old-format reports through the new analyzer
```

`analyzer.py` does not depend on Elastic; it is made of pure functions.

```bash
pytest    # 30 tests
```

The critical tests: the same SQL repeating across *different* transactions yields `waste = 0`; repeating N times within the *same* transaction yields `waste = (N−1) × median`.

The rationale behind the formulas — and why span-cap detection is not simply `max()` — lives in the `analyzer.py` docstrings.

## Requirements

- Elasticsearch 7.x with APM indices (`apm-7.17.1-*`)
- Python 3.10+
- Transaction and span documents must fall inside the same time window

If your index pattern differs, change `INDEX_PATTERN` in `scraper.py`.

## License

MIT — see [LICENSE](LICENSE).

---

<a name="türkçe"></a>

# Türkçe

Elastic APM verisinden **gerçek N+1 sorgu problemlerini** bulur: döngü içinde SQL çalıştıran, eager-load gereken, lazy-loading yüzünden yüzlerce round-trip yapan endpoint'ler.

## Sorun

Çoğu APM analizi *hacim* ölçer, *verimsizlik* değil. "En çok toplam SQL süresi harcayan endpoint" listesi aslında popülerlik sıralamasıdır — çok çağrılan sağlıklı bir endpoint her zaman tepede çıkar.

| Endpoint | Çağrı | Toplam israf | İsraf % |
|---|---:|---:|---:|
| `Orders/GetActiveOrders` | 459 | 9,150 ms | **0%** |
| `Inventory/GetRemainingStock` | 36 | 7,233 ms | **64%** |

Toplam israfları benzer. Ama birincisi sağlıklı, sadece çok çağrılıyor. İkincisi süresinin üçte ikisini tekrar eden sorgularda harcıyor — optimize edilmesi gereken o.

## Yöntem

N+1, aynı SQL şablonunun **tek bir transaction içinde** tekrar etmesidir. Aynı sorgunun farklı transaction'larda tekrarı normaldir; sadece o endpoint çok çağrılmış demektir. Bu ayrımı yapmayan araçlar 1500 kez çağrılan temiz bir endpoint'i "1500 kez tekrar eden sorgu" diye raporlar.

Çağrı başına israf:

```
waste_ms = Σ_şablon  (n − 1) × medyan(o şablonun süreleri)
```

`n`, o transaction içindeki tekrar sayısıdır. Bir sorgu meşrudur, fazlası israf. Medyan kullanılır ki tek bir yavaş outlier toplamı şişirmesin.

Endpoint bazında iki mercek:

- **`total_waste_ms`** — neyi düzeltirsen en çok kazanırsın
- **`waste_pct`** = `median_waste / median_duration` — hangisi en verimsiz

## Kurulum

```bash
pip install -r requirements.txt
cp config.example.json config.json
```

| Anahtar | Açıklama |
|---|---|
| `elastic_url` | Elasticsearch adresi |
| `target_services` | Analiz edilecek `service.name` listesi |
| `batch_size` | Scroll sayfa boyutu (10000 makul) |
| `lookback_minutes` | Son N dakika (`1440` = 24 saat) |
| `start_time` | Alternatif: bu andan sonrası. ISO + timezone (`2026-07-08T11:29:00+03:00`). Verilirse `lookback_minutes` yok sayılır |
| `max_docs` | Güvenlik valfi. `null` = sınırsız |
| `min_calls` | Bu sayıdan az çağrılan endpoint istatistik üretmez |

> APM `@timestamp`'i UTC saklar. `lookback_minutes` yerel offset'i otomatik ekler. `start_time`'ı elle yazarken offset ekle (`+03:00`) ya da UTC yaz (`...Z`).

## Kullanım

```bash
python scraper.py    # Elastic'ten kaz → <servis>_<tarih>_apm_report.json
python report.py     # JSON → markdown + konsol özeti
```

Ham span'ler diske yazılmaz, akış halinde tüketilir: 1.1 milyon span işlenir, ~500 KB rapor çıkar.

## Rapor

**1. Öncelik** — `total_waste_ms` sıralı.

```
 waste(ms) |  calls |  repeat | waste% | endpoint
     9,150 |    459 |    2/15 |     0% | POST Orders/GetActiveOrders
     7,233 |     36 |    5/12 |    64% | POST Inventory/GetRemainingStock
```

`repeat` sütunu `medyan/maks`. `2/15` = tipik çağrıda 2 tekrar, en kötüsünde 15. Medyan düşük ama maks yüksekse **veriye bağlı N+1**: veri büyüdükçe sorgu sayısı artıyor.

**2. Verimsizlik** — `waste_pct` sıralı. Sürenin ne kadarı boşa gidiyor.

**3. Kanıt** — en kötü transaction'ın SQL dökümü. Verimsizliğe göre sıralı, toplam israfa göre değil; çok çağrılan ama israfsız endpoint burada yer kaplamamalı.

```
POST Inventory/GetRemainingStock  (64% waste)
  tx=fc4b8037048699ad  trace=a3f9...  (max 12 repeats)
     10x   94.30ms/query  =  948ms
         select count(*) from ("ORDER_LINE" N0 inner join "ORDER" N1 on ...
```

`trace` değerini Kibana'da açıp tam waterfall'ı görebilirsin.

**4. Kesik** — APM agent transaction başına span sayısını sınırlar (`transaction_max_spans`, varsayılan 500). Tavana çarpan endpoint'lerin gerçek N+1'i raporlanandan kötüdür. Tavan veriden tespit edilir: birden fazla transaction tam olarak aynı span sayısında duruyorsa, o bir tavandır.

### Bulguları okuma

Kanıttaki desen çözümü söyler:

| Desen | Anlamı | Çözüm |
|---|---|---|
| Tek parametreli `IN`, 0.2–0.5 ms, referans tablosu (`CURRENCY`, `LANGUAGE`) | Lookup tablosu lazy-load | Cache |
| Aynı ilişki tablosu 10+ kez | Koleksiyon lazy-load | Eager-load / `Include` |
| Ağır `count(*)` veya JOIN, 50 ms+ | Sorgu döngü içinde | Sorguyu döngüden çıkar |

Tek parametreli `IN` şablonları `[single-param IN]` etiketiyle işaretlenir — ORM'in tekil obje yükleme imzasıdır.

## Uyumluluk

Kod agent'a özgü hiçbir alan okumaz. Kullandığı alanlar (`processor.event`, `transaction.id`, `span.db.statement`, `span.duration.us`) her APM agent'ının yazdığı standart ECS alanlarıdır.

Tek istisna SQL parametre normalizasyonudur. `analyzer.py` `@p0`, `@p1` biçimini varsayar — bu **.NET** (ADO.NET, Entity Framework, XPO) imzasıdır. Başka runtime'larda:

| Agent | Parametre | Durum |
|---|---|---|
| .NET | `@p0`, `@p1` | Tam destek |
| Java (JDBC, Hibernate) | `?` | N+1 bulunur, `[single-param IN]` etiketi çalışmaz |
| Node (pg) | `$1`, `$2` | Aynı |
| Python (psycopg2) | `%s` | Aynı |

Diğer agent'lar için `analyzer.py` içindeki `_IN_PARAMS_RE` ve `_SINGLE_IN_RE` desenlerini uyarlaman yeterli. Tekrar sayımı ve `waste_ms` hesabı parametre biçiminden bağımsız çalışır.

## Yapı

```
scraper.py    Elastic scroll → span'leri analyzer'a akıtır → rapor JSON'u
analyzer.py   normalize + transaction agregasyonu + waste hesabı
report.py     JSON → markdown + konsol
backfill.py   eski format raporları yeni analyzer'dan geçirir
```

`analyzer.py` Elastic'e bağımlı değildir, saf fonksiyonlardan oluşur.

```bash
pytest    # 30 test
```

Kritik testler: aynı SQL *farklı* transaction'larda tekrar ederse `waste = 0`; *aynı* transaction'da N kez tekrar ederse `waste = (N−1) × medyan`.

Formüllerin gerekçesi ve span tavanı tespitinin neden `max()` olmadığı `analyzer.py` docstring'lerinde (İngilizce).

## Gereksinimler

- Elasticsearch 7.x, APM index'leri (`apm-7.17.1-*`)
- Python 3.10+
- Transaction ve span dökümanları aynı zaman penceresinde olmalı

Index pattern farklıysa `scraper.py` içindeki `INDEX_PATTERN` sabitini değiştir.

## Lisans

MIT — bkz. [LICENSE](LICENSE).
