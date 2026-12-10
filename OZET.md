# MiniDB – Türkçe Özet

Bu belge, Python bilmeyen ama bilgisayar mühendisliği okuyan biri için yazıldı. Amaç, MiniDB'de
her adımda ne yapıldığını, hangi dosyanın ne işe yaradığını ve arkasındaki bilgisayar bilimi
kavramlarını sade bir dille anlatmak.

## MiniDB nedir?

MiniDB, SQLite'a benzeyen küçük bir ilişkisel veritabanı motorudur. Bütün veritabanı tek bir
dosyada (ör. `kutuphane.db`) durur. SQL komutlarını (`CREATE TABLE`, `INSERT`, `SELECT`, `JOIN`,
`GROUP BY`...) anlar ve çalıştırır. Elektrik kesilse ya da program çökse bile commit edilmiş veriyi
kaybetmez. Sadece Python'un standart kütüphanesiyle yazıldı, dış kütüphane kullanmaz.

Python hakkında bilmen gereken kadarı şu: Python'da bir **dosya** bir *modüldür*, bir **klasör**
ise bir *pakettir*. `class` bir sınıf tanımlar, `def` bir fonksiyon tanımlar. Kodun çoğu bu iki
yapıdan oluşur.

## Katmanlar (yukarıdan aşağı)

```
SQL metni  ->  Lexer/Parser  ->  AST  ->  Planlayıcı  ->  Operatör ağacı  ->  Sonuç
                                           |                    |
                                        Katalog            B+Tree'ler
                                                               |
                                                    Pager + Buffer pool
                                                               |
                                               WAL (.wal)  +  Veritabanı dosyası (.db)
```

## Fazlar: ne yapıldı, hangi dosya ne işe yarıyor?

### Faz 1 – Pager ve dosya formatı (`minidb/storage/pager.py`, `page.py`)

- Dosya, 4096 baytlık eşit **sayfalara** bölünür; n. sayfa dosyada `n × 4096` baytında başlar.
  İşletim sistemleri ve diskler zaten blok blok okuyup yazdığı için bu düzen verimlidir.
  Buna **sayfalama (paging)** denir.
- 0 numaralı sayfa **dosya başlığıdır**: "bu bir MiniDB dosyası" diyen sihirli bayt dizisi
  (magic number), sürüm, sayfa sayısı, boş sayfa listesinin başı gibi bilgileri tutar.
- Her sayfanın son 4 baytı bir **CRC32 sağlama toplamıdır (checksum)**. Sayfa her okunduğunda
  toplam yeniden hesaplanır. Tutmazsa dosya bozulmuş demektir ve açık bir hata verilir.
- **Buffer pool (tampon havuzu):** Diskten okunan sayfalar bellekte tutulur. Yer dolunca en uzun
  süredir kullanılmayan sayfa atılır; bu politikaya **LRU (Least Recently Used)** denir. Değiştirilmiş
  sayfalar ("kirli" sayfalar) ayrı tutulur ve commit'e kadar diske yazılmaz.
- **Free list:** Silinen verilerden boşalan sayfalar bir bağlı listede tutulur ve yeni sayfa
  gerektiğinde önce bunlar kullanılır.

### Faz 2 – Kayıt serileştirme (`minidb/storage/record.py`, `keys.py`, `overflow.py`)

- Bir tablo satırı bayt dizisine çevrilir (**serileştirme**). Küçük sayılar az yer kaplasın diye
  **varint** kullanılır: her bayttan 7 bit veri, 1 bit "devamı var" işareti.
- `keys.py`, **sıralamayı koruyan anahtar kodlaması** yapar. Değerler öyle baytlara çevrilir ki
  bayt dizilerini karşılaştırmak, değerleri SQL kurallarıyla karşılaştırmakla aynı sonucu verir
  (NULL < sayılar < metin). Böylece B+Tree hızlı bayt karşılaştırması kullanabilir.
- Bir sayfaya sığmayacak kadar uzun değerler **overflow sayfaları** zincirine taşınır.

### Faz 3 – B+Tree (`minidb/storage/btree.py`)

- **B+Tree**, veritabanlarının temel veri yapısıdır. Dengeli ve çok dallı bir ağaçtır. Bütün veriler
  yapraklarda durur, iç düğümlerde sadece yol gösteren ayraç anahtarlar bulunur. Ağaç çok geniş ve
  çok sığ olduğu için milyonlarca kayıtta bile bir anahtarı bulmak 3–4 sayfa okumak demektir.
- Yapraklar soldan sağa birbirine bağlıdır. Bu sayede "1000 ile 2000 arasındaki kayıtlar" gibi bir
  **aralık sorgusu** (range scan), başlangıç noktası bulunduktan sonra sadece yan yana yürüyerek
  yapılır. Bunu yapan nesneye **cursor** denir.
- Dolan düğüm ikiye **bölünür (split)**. Çok boşalan düğüm kardeşiyle **birleşir (merge)** ya da
  kardeşinden eleman alır (**redistribute**).
- 50.000 rastgele işlemlik bir **stres testi** ağacı Python'un sözlüğüyle karşılaştırır ve her 1000
  işlemde bir ağacın kurallarının (**invariant**: sıralı anahtarlar, tüm yaprakların aynı derinlikte
  olması vb.) bozulmadığını kontrol eder.

### Faz 4 – Katalog (`minidb/catalog/`)

- Tabloların ve indekslerin tanımları (**şema**) da veritabanının içinde, `minidb_master` adlı bir
  sistem tablosunda saklanır (SQLite'taki `sqlite_master` gibi). Veritabanı kapatılıp açılınca şema
  buradan yeniden okunur.

### Faz 5 – SQL lexer ve parser (`minidb/sql/`)

- **Lexer** (`lexer.py`) SQL metnini anlamlı parçalara (**token**) ayırır: anahtar kelime, isim,
  sayı, metin, operatör.
- **Parser** (`parser.py`) bu parçalardan bir **AST (Soyut Sözdizim Ağacı)** kurar. Kullanılan teknik
  **recursive descent** (özyinelemeli iniş) yöntemidir: gramerdeki her kural bir fonksiyondur ve
  fonksiyonlar birbirini çağırır. İşlem önceliği (`*`'nın `+`'dan önce gelmesi gibi) bu çağrı
  sırasıyla sağlanır.
- Hata mesajları satır ve sütun numarası içerir, ör. `expected FROM but found 'FORM' (line 1, column 10)`.

### Faz 6 – Kısıtlar (`minidb/execution/dml.py`, `values.py`)

- `PRIMARY KEY`, `NOT NULL`, `UNIQUE`, `DEFAULT` ve tip kontrolü burada yapılır.
- **Üç değerli mantık:** SQL'de bir karşılaştırma doğru ve yanlışın yanında "bilinmiyor" (NULL) da
  olabilir. `NULL = NULL` doğru değildir, sonucu NULL'dır. `WHERE` sadece kesin doğru olan satırları
  alır.

### Faz 7 – Çalıştırıcı / Executor (`minidb/execution/operators.py`, `expressions.py`)

- **Volcano (iterator) modeli:** Sorgu planı operatörlerden oluşan bir ağaçtır (Tarama, Filtre,
  Birleştirme, Sıralama...). Her operatör `next()` çağrıldığında bir sonraki satırı üretir ve
  çocuklarından satırları ihtiyaç oldukça çeker. Satırlar boru hattından tek tek akar.
- **Hash join:** İki tabloyu birleştirirken birinden bir **hash tablosu** kurulur, diğerinin her
  satırı bu tabloda aranır.
- **External merge sort:** Sıralanacak veri belleğe sığmazsa parça parça sıralanıp geçici dosyalara
  yazılır, sonra bu sıralı parçalar birleştirilir (merge). Geçici dosyalar iş bitince silinir.
- İfadeler (`WHERE yas > 30` gibi) her satır için yeniden yorumlanmaz; bir kez küçük fonksiyonlara
  **derlenir**. Bu, saf Python'da önemli bir hız kazancıdır.

### Faz 8 – İkincil indeksler (`minidb/execution/dml.py`)

- Bir sütun üzerine kurulan indeks, (sütun değeri + rowid) anahtarlı ayrı bir B+Tree'dir.
- INSERT, UPDATE ve DELETE her yapıldığında tablo ile birlikte bütün indeksleri de güncellenir.
  `check_integrity()` fonksiyonu indekslerin tabloyla birebir aynı kaldığını doğrular.

### Faz 9 – Sorgu planlayıcı (`minidb/planner/`)

- **Maliyet tabanlı planlama:** Planlayıcı aynı sorgu için birkaç olası planın maliyetini tahmin eder
  ve en ucuzunu seçer. Örneğin indeksli bir sütunda eşitlik koşulu varsa, indeks taraması tüm tabloyu
  taramaktan ucuz olabilir. Tahminler `ANALYZE` komutunun topladığı **istatistiklere** dayanır
  (satır sayısı, farklı değer sayısı, min/max).
- **Predicate pushdown:** Filtreler mümkün olduğunca erken, yani tabloyu okurken uygulanır; böylece
  JOIN'e daha az satır girer.
- `EXPLAIN` seçilen planı girintili bir ağaç olarak gösterir.

### Faz 10 – Transaction ve dayanıklılık (`minidb/txn/wal.py`, `lock.py`)

- **ACID**'in A (atomiklik) ve D (dayanıklılık) harfleri burada sağlanır.
- **WAL (Write-Ahead Log, önceden yazılan günlük):** COMMIT sırasında değişen sayfaların tam
  kopyaları ana dosyaya değil, önce `.wal` dosyasının sonuna eklenir ve `fsync` ile diske
  zorlanır. COMMIT ancak bundan sonra "tamam" der.
- **Checkpoint:** Arada bir WAL'daki sayfalar ana dosyaya kopyalanır ve WAL boşaltılır.
- **Recovery (kurtarma):** Program çökerse, bir sonraki açılışta WAL taranır. Sonunda "commit"
  kaydı olan transaction'lar uygulanır, yarım kalanlar atılır.
- **Kilit:** Aynı anda tek bir süreç yazabilsin diye `.lock` dosyası işletim sistemi kilidiyle
  kilitlenir. Süreç ölürse kilidi işletim sistemi kendisi bırakır.
- **Crash testi:** Ayrı bir süreç veri yazarken rastgele anlarda öldürülür. Ardından commit edilmiş
  her verinin eksiksiz olduğu, commit edilmemiş verinin ise hiç olmadığı doğrulanır.

### Faz 11 – CLI (`minidb/cli/`)

- `python -m minidb veri.db` ile açılan etkileşimli kabuk. Sonuçları hizalı tablo olarak yazar ve
  `.tables`, `.schema`, `.import`, `.export` gibi komutları destekler. Bir betik dosyası da
  yönlendirilebilir: `python -m minidb veri.db < betik.sql`.

### Faz 12 – Diferansiyel test (`tests/sqlgen.py`, `tests/test_differential.py`)

- **Diferansiyel test:** Aynı rastgele sorgular hem MiniDB'de hem de Python'un içindeki gerçek
  SQLite'ta çalıştırılır ve sonuçlar karşılaştırılır. "Doğru cevap" elle yazılmaz; SQLite referans
  alınır. Fark çıkarsa sorgu ve veri otomatik olarak **küçültülür (shrinking)** ve hatayı gösteren en
  kısa SQL betiği yazdırılır.
- Test paketi 2400 sorgu çalıştırır. Geliştirme sırasında yaklaşık 80.000 sorgu daha denendi. Bilinçli
  farklar `docs/SQLITE_DIFFERENCES.md` dosyasında listelenir.

### Faz 13 – Benchmark (`benchmarks/`, `BENCHMARK.md`)

- 100.000 satır ekleme, indeksli ve indekssiz sorgular ve join'ler hem MiniDB'de hem SQLite'ta
  ölçüldü. Saf Python olduğu için MiniDB işe göre 4 ile 80 kat arasında daha yavaş. Bu beklenen bir
  sonuçtur ve sayılar olduğu gibi raporlandı.

### Faz 14 – TCP sunucu (`minidb/server/`)

- Veritabanı ağ üzerinden (sadece `127.0.0.1`) kullanılabilir. İstek ve cevaplar satır satır JSON
  olarak gider. Birden çok istemci aynı anda bağlanabilir; bellekteki yapılar thread-safe olmadığı
  için her işlem tek bir **global kilit** ile sıraya sokulur.

## Klasör yapısı

| Yol | Ne var? |
|---|---|
| `minidb/constants.py` | Bütün sabitler (sayfa boyutu, limitler...) tek yerde |
| `minidb/errors.py` | Hata sınıfları |
| `minidb/database.py` | Kullanıcının çağırdığı `Database` sınıfı; komutları dağıtır, transaction'ları yönetir |
| `minidb/storage/` | Sayfalar, pager, kayıt ve anahtar kodlama, B+Tree |
| `minidb/catalog/` | Şema ve istatistikler |
| `minidb/sql/` | Lexer, AST, parser |
| `minidb/planner/` | Planlayıcı ve maliyet modeli |
| `minidb/execution/` | Operatörler, ifade derleyici, aggregate'ler, DML |
| `minidb/txn/` | WAL ve kilit |
| `minidb/cli/` | Komut satırı kabuğu |
| `minidb/server/` | TCP sunucu ve istemci |
| `tests/` | Testler (`python -m pytest -q` hızlı testler, `-m slow` yavaş testler) |
| `docs/` | Mimari belge ve SQLite farkları |

## Mülakatta sorulabilecek 10 soru

1. **Neden B+Tree, neden hash tablosu değil?**
   B+Tree anahtarları sıralı tutar. Bu yüzden eşitlik aramasının yanında aralık sorgularını ve
   sıralı okumayı da verimli yapar. Ağaç sığdır, yani az sayıda disk sayfası okunur. Hash tablosu
   sadece eşitlik aramasında iyidir.

2. **B+Tree'de düğüm bölünmesi ve birleşmesi nasıl çalışır?**
   Taşan düğüm ortadan ikiye ayrılır ve ayraç anahtar ebeveyne eklenir; ebeveyn de taşarsa bölünme
   yukarı yayılır. Kök bölünürse ağaç bir kat uzar. Silmede çok boşalan düğüm kardeşiyle birleşir,
   sığmıyorsa elemanlar ikisi arasında eşit paylaştırılır.

3. **Buffer pool ne işe yarar? LRU nedir?**
   Disk erişimi bellekten binlerce kat yavaştır. Buffer pool sık kullanılan sayfaları bellekte
   tutar. Yer dolunca en uzun süredir kullanılmayan sayfa çıkarılır; bu kurala LRU denir.

4. **WAL nasıl çalışır, neden ana dosyaya doğrudan yazmıyoruz?**
   Önce değişiklikler günlüğe yazılır ve `fsync` ile diske zorlanır. Ana dosya sonra (checkpoint'te)
   güncellenir. Çökme olursa günlükteki commit edilmiş kayıtlar yeniden uygulanır. Ana dosyaya
   doğrudan yazılsaydı, yarım kalan bir işlem dosyayı tutarsız bırakabilirdi.

5. **"No-steal" politikası nedir, avantajı ve dezavantajı ne?**
   Commit edilmemiş kirli sayfalar asla diske yazılmaz. Avantajı: geri alma (rollback) için
   "undo" günlüğü gerekmez, bellekteki kopyaları atmak yeterlidir. Dezavantajı: bir transaction'ın
   değiştirdiği her şey belleğe sığmalıdır.

6. **Volcano / iterator modeli nedir?**
   Her operatörün `open`, `next` ve `close` metotları vardır. Üstteki operatör alttakinden satırları
   tek tek çeker. Bellek kullanımı düşüktür ve operatörler lego gibi birleştirilebilir. Dezavantajı,
   satır başına fonksiyon çağrısı maliyetidir.

7. **Maliyet tabanlı planlayıcı indeks kullanıp kullanmayacağına nasıl karar verir?**
   Her plan için okunacak satır sayısını tahmin eder. Tam tarama N satır okur. İndeks taraması
   eşleşen M satırı okur, ama her satırı rastgele erişimle getirdiği için satır başına daha
   pahalıdır. Sütunda sadece iki farklı değer varsa (ör. aktif/pasif) indeks satırların yarısını
   getirir ve tam tarama daha ucuz çıkar. Bu tahminler `ANALYZE` istatistiklerine dayanır.

8. **Hash join ile nested loop join arasındaki fark nedir?**
   Nested loop her satır çiftini dener (L×R), her koşulla çalışır ve küçük tablolarda iyidir. Hash
   join küçük tabloyla bir hash tablosu kurar ve diğer tablonun her satırını bu tabloda arar
   (yaklaşık L+R). Sadece eşitlik koşulunda kullanılabilir.

9. **SQL'de NULL neden özel? Üç değerli mantık örnek ver.**
   NULL "bilinmeyen değer" demektir. `NULL = 5` sonucu NULL'dır, yanlış değildir. `NULL AND FALSE`
   yanlıştır, `NULL OR TRUE` doğrudur. `x NOT IN (1, NULL)` ifadesi hiçbir zaman doğru olamaz,
   çünkü x'in NULL'a eşit olup olmadığı bilinmiyor.

10. **Bir veritabanı motorunun doğru çalıştığını nasıl test edersin?**
    Katman katman birim testleri yazılır. Veri yapılarının kuralları (invariant) düzenli olarak
    kontrol edilir. Rastgele işlemlerle stres testi yapılır. Süreç öldürülerek crash testi yapılır.
    En güçlüsü de diferansiyel testtir: aynı rastgele sorguları SQLite gibi güvenilir bir motorla
    karşılaştırmak ve fark çıkınca vakayı otomatik küçültmek.
