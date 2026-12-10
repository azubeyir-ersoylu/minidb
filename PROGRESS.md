# MiniDB – İlerleme

## Biten fazlar

- [x] Faz 1 – Pager ve dosya formatı (sayfa başlığı, LRU buffer pool, kirli sayfa takibi, free list, CRC32)
- [x] Faz 2 – Kayıt serileştirme (varint, NULL/INTEGER/REAL/TEXT/BOOLEAN, overflow zincirleri, sıralamayı koruyan anahtar kodlaması)
- [x] Faz 3 – B+Tree (insert/search/delete, bayt tabanlı bölme, birleştirme/yeniden dağıtma, yaprak zinciri, cursor, invariant kontrolü, 50.000 işlemlik stres testi)
- [x] Faz 4 – Katalog (minidb_master ve minidb_stat sistem tabloları, şemalar kapatıp açınca korunuyor)
- [x] Faz 5 – SQL lexer ve recursive-descent parser → AST (satır/sütun bilgili hata mesajları)
- [x] Faz 6 – Kısıtlar (PRIMARY KEY, NOT NULL, UNIQUE, DEFAULT, tip kontrolü, üç değerli mantık)
- [x] Faz 7 – Executor (Volcano: SeqScan, IndexScan, Filter, Project, NestedLoopJoin, HashJoin, external merge Sort, HashAggregate, Limit, Distinct)
- [x] Faz 8 – İkincil indeksler (anahtar + rowid, benzersiz olmayan anahtarlar, INSERT/UPDATE/DELETE ile senkron, `check_integrity()`)
- [x] Faz 9 – Maliyet tabanlı planlayıcı (istatistikler, IndexScan/SeqScan seçimi, HashJoin/NestedLoop seçimi, predicate pushdown, EXPLAIN, ANALYZE)
- [x] Faz 10 – Transaction ve dayanıklılık (BEGIN/COMMIT/ROLLBACK, redo WAL, checkpoint, recovery, msvcrt kilidi, süreç öldürmeli crash testleri)
- [x] Faz 11 – CLI (REPL, çok satırlı sorgular, .tables/.schema/.indexes/.timer/.import/.export/.help/.quit, stdin yönlendirmesi, -c seçeneği)
- [x] Faz 12 – sqlite3 ile diferansiyel test (12 şema × 200 = 2400 sorgu + DML akışları, otomatik küçültücü, regresyon testleri, docs/SQLITE_DIFFERENCES.md)
- [x] Faz 13 – Benchmark (benchmarks/run_benchmarks.py, 100.000 satır, BENCHMARK.md gerçek ölçümler)
- [x] Faz 14 (bonus) – TCP sunucu (127.0.0.1, JSON-lines), istemci, `--serve`/`--connect`, çoklu istemci (global kilit), istemciye ait transaction
- [x] Dokümantasyon – README.md (İngilizce, mermaid mimari diyagramı), docs/ARCHITECTURE.md, docs/SQLITE_DIFFERENCES.md, OZET.md (Türkçe, 10 mülakat sorusu), MIT LICENSE

## Sıradaki adım

Tüm fazlar tamamlandı. Son durum: 311 hızlı + 7 yavaş test, hepsi geçiyor (skip/xfail yok).
Olası ileri işler: join sıralaması optimizasyonu, OR/IN için indeks kullanımı, VACUUM, eşzamanlı okuyucular.

## Kararlar

1. **Sayfa düzeni:** 4096 byte'lık sayfanın son 4 byte'ı CRC32 checksum. Sayfa 0 dosya başlığı
   (magic, sürüm, sayfa boyutu, sayfa sayısı, free list başı/uzunluğu, şema çerezi, değişiklik sayacı).
   Gerekçe: checksum'ı sona koymak içerik ofsetlerini basit tutar; her okuma doğrulanır.
2. **Buffer pool çözülmüş nesneleri tutar:** Önbellekte ham byte yerine çözülmüş sayfa nesneleri
   (B+Tree düğümü = Python listeleri) tutulur, byte'a çevirme sadece commit anında yapılır.
   Gerekçe: saf Python'da her erişimde sayfa parse etmek en büyük maliyet olurdu.
3. **No-steal, iki ayrı havuz:** Temiz sayfalar LRU `OrderedDict`'te, kirli sayfalar ayrı bir
   sözlükte tutulur. Kirli sayfalar hiçbir zaman tahliye edilmez; kapasite sadece temiz sayfalara
   uygulanır. Sonuç: bir transaction'ın boyutu belleğe sığmalıdır (bilinen sınırlama).
4. **İfade düzeyi geri alma (statement savepoint):** Bir ifade bir sayfaya ilk kez yazarken sayfanın
   önceki kirli kopyası (temizse sadece "temizdi" bilgisi) günlüğe alınır. Açık bir transaction
   içinde başarısız olan ifade, önceki ifadeleri bozmadan geri alınır (SQLite davranışı).
5. **Free list:** Boşaltılan sayfalar tek bağlı liste olarak (her serbest sayfa bir sonrakini
   gösterir) tutulur; tahsis önce free list'ten yapılır.
6. **Yeni dosya:** Boyutu bir sayfadan küçük dosya (boş ya da oluşturma sırasında yarım kalmış) yeni
   veritabanı kabul edilir ve baştan başlatılır.
7. **Kayıt formatı:** varint sütun sayısı + her sütun için tip etiketi ve yükü. INTEGER zig-zag varint,
   REAL 8 byte double, TEXT varint uzunluk + UTF-8. 0 ve 1 için yüksüz özel etiketler (BOOLEAN bunları
   kullanır). BOOLEAN ayrı bir tip olarak saklanmaz, 0/1 tamsayıdır.
8. **Sıralamayı koruyan (memcomparable) anahtarlar:** B+Tree anahtarları `bytes`; karşılaştırma C'de
   yapılan byte karşılaştırmasıdır. NULL < sayılar < TEXT. Sayılar `float(v)` + 2 byte kalan ile
   kodlanır; böylece INTEGER ve REAL 2**53 üstünde bile tam doğru karşılaştırılır. Her bileşen
   önek-özgür (prefix-free) olduğundan bileşik anahtar basit birleştirmedir ve bitleri ters çevirmek
   sırayı tersine çevirir (ORDER BY DESC için kullanılır).
9. **Overflow:** 800 byte'tan uzun değerler tamamen overflow sayfa zincirine taşınır; yaprakta sadece
   (toplam uzunluk, ilk sayfa) referansı kalır. Böylece bir yaprak hücresi en fazla ~1330 byte olur ve
   her bölmede iki yarı da sayfaya sığar.
10. **B+Tree kapasitesi bayt cinsinden:** Anahtarlar değişken uzunlukta olduğu için düğüm dolu/az dolu
    kararı hücre sayısıyla değil bayt ile verilir. Taşan düğüm bayt orta noktasından bölünür; çeyrekten az
    dolu kök-dışı düğüm kardeşiyle birleştirilir, sığmıyorsa girdiler eşit dağıtılır. Ayraç değişince
    ebeveyn taşabileceği için silme yolu da bölme sonucunu yukarı taşıyabilir.
11. **Sabit kök sayfası:** Kök bölünürken içeriği yeni bir sayfaya taşınır, kök numarası değişmez; tek
    çocuklu iç kök çocuğunu içine çeker. Böylece katalogdaki kök sayfa numaraları hiç güncellenmez.
12. **Invariant'lar:** anahtar sırası ve ayraç sınırları, iç düğümde `len(keys)+1` çocuk ve en az bir
    anahtar, kök dışı yaprak boş değil, tüm yapraklar aynı derinlikte, bayt sayacı doğru, yaprak zinciri
    sıralı yapraklarla aynı, overflow uzunlukları doğru, hiçbir sayfa iki kez kullanılmıyor. Minimum
    doluluk invariant olarak *kontrol edilmez*: ayraç kısalması veya değer küçültme (replace) bir düğümü
    yeniden dengelemeden eşiğin altına düşürebilir; bu doğruluk değil sadece alan verimliliği sorunudur.
13. **Katalog JSON tanımı tutar:** `minidb_master` satırı (type, name, tbl_name, rootpage, sql,
    definition). `sql` insanlar için üretilmiş CREATE metnidir; şema açılışta `definition` JSON'undan
    kurulur. Gerekçe: depolama formatı SQL gramerinden bağımsız kalır, katalog parser'a bağımlı olmaz.
    Bu yüzden DEFAULT sadece sabit (literal) değer kabul eder.
14. **Otomatik indeksler:** PRIMARY KEY ve her UNIQUE grubu için `minidb_autoindex_<tablo>_<n>` adlı
    benzersiz indeks oluşturulur (aynı sütun listesi bir kez). PRIMARY KEY sütunları NOT NULL olur.
    Otomatik indeksler DROP INDEX ile silinemez. Tablo ve indeks adları aynı ad alanını paylaşır,
    büyük/küçük harf duyarsızdır; `minidb_` öneki sisteme ayrılmıştır.
15. **Rowid:** Yeni satırın rowid'i tablodaki en büyük rowid + 1'dir (SQLite'ın AUTOINCREMENT'siz
    davranışı). En sondaki satır silinirse rowid'i tekrar kullanılabilir.
16. **Ayrılmış kelime kümesi küçük tutuldu:** Sadece gerçekten belirsizlik yaratan kelimeler (SELECT,
    FROM, JOIN, NULL...) ayrılmıştır; KEY, TRANSACTION, CONSTRAINT gibi kelimeler bağlamsal olarak
    tanınır. Böylece `name`, `key`, `value` gibi sütun adları tırnaksız kullanılabilir.
17. **AST değişmez ve yapısal olarak karşılaştırılabilir:** Tüm düğümler `frozen` dataclass; konum
    bilgisi karşılaştırmaya katılmaz. Planlayıcı SELECT ifadesini GROUP BY ifadesiyle bu sayede eşler.
    "GROUP BY'da olmayan sütun" hatası isim çözümlemesi gerektirdiği için planlayıcıda (binder) verilir.
18. **Ek sözdizimi:** CASE, CAST, EXISTS ve skaler alt sorgu (korelasyonsuz), `||` birleştirme,
    `?` parametreleri, `LIMIT a, b` biçimi de desteklenir. FROM içinde alt sorgu desteklenmez.
19. **İfade derleyici:** AST her satır için yorumlanmaz; bir kez Python closure ağacına derlenir
    (sütun erişimi `operator.itemgetter`, sabit karşılaştırmalar özel closure).
20. **Volcano + generator:** Her operatör `open/next/close` arayüzü sunar; içeride Python generator'ları
    zincirlenir (çekme tabanlı, satır satır akış, düşük ek yük).
21. **Gizli rowid sütunu:** Tablo taramaları satırın sonuna rowid ekler; `SELECT *` bunu göstermez ama
    `SELECT rowid` çalışır. UPDATE/DELETE hedef satırları önce tamamen toplar (Halloween problemi).
22. **Tip kontrolü katı:** INTEGER sütun tam sayı (ve tam sayı değerli REAL) kabul eder, REAL sütun
    INTEGER'ı REAL'e çevirir, TEXT sadece metin, BOOLEAN sadece 0/1. SQLite'ın tip yakınlığı (affinity)
    dönüşümleri ('5' → 5) yapılmaz, açık bir tip hatası verilir. Tipsiz sütun (ANY) her şeyi kabul eder.
    Metin üzerinde aritmetik de tip hatasıdır.
23. **INTEGER PRIMARY KEY otomatik değer:** Tek sütunlu INTEGER PRIMARY KEY değeri verilmezse
    `max(pk)+1` atanır (rowid'den bağımsız, PK benzersiz indeksinden okunur).
24. **Sıralama anahtarı:** ORDER BY anahtarları sıralamayı koruyan bayt dizileridir; DESC bileşen
    bitleri ters çevrilir. Böylece hem bellek içi sıralama hem dış birleştirme (heapq.merge) sadece
    `bytes` karşılaştırır. Bellek limiti satır sayısıyla tanımlıdır (`SORT_MEMORY_ROWS`); aşılınca
    sıralı "run" dosyaya yazılır, 64'ten fazla run varsa çok geçişli birleştirme yapılır; dosyalar
    `finally` içinde kapatılıp silinir.
25. **NestedLoopJoin iç tarafı bir kez belleğe alır:** Alt sorgular korelasyonsuz olduğundan iç girdi
    dış satıra bağlı değildir; her dış satır için yeniden taramak yerine bir kez materialize edilir.
26. **Açık transaction içinde ifade hatası:** Sadece o ifade geri alınır, transaction açık kalır
    (SQLite davranışı). Autocommit modunda ifade kendi transaction'ında çalışır.
27. **SUM taşması hata verir, TOTAL vermez;** REAL toplamlar Neumaier (Kahan) toplamıyla yapılır.
28. **İndeks anahtarı = sütun değerleri + rowid:** Benzersiz olmayan indekste aynı değerler rowid ile
    ayrışır ve rowid sırasında durur. Benzersizlik, aynı önekle (rowid hariç) başka girdi var mı diye
    önek taramasıyla kontrol edilir; NULL içeren anahtarlar birbirinden farklı sayılır.
29. **`check_integrity()`:** Tüm B+Tree invariant'ları, her indeksin tabloyla birebir eşleşmesi ve her
    sayfanın tam olarak bir sahibi olması (ağaç, overflow, free list, başlık) kontrol edilir. Testler ve
    crash testleri bunu kullanır.
30. **Maliyet modeli satır ziyareti sayar:** SeqScan = N, IndexScan = log2(N) + M·3 (rastgele erişim
    katsayısı), HashJoin = L + 1.5·R, NestedLoop = L·R. Seçicilik ANALYZE istatistiklerinden (satır
    sayısı, ayrık değer, NULL sayısı, min/max) gelir; yoksa sabit tahminler (eşitlik 10 satır, aralık
    %25) kullanılır. Bu yüzden ANALYZE öncesi düşük kardinaliteli indeksli sütunda IndexScan, sonrasında
    SeqScan seçilir (test edildi).
31. **IndexScan kapsamı:** İndeks sütunlarının önekinde eşitlik + sonraki sütunda alt/üst sınır
    (`<, <=, >, >=, BETWEEN`, ters yazılmış `5 < x` dahil). Sınır ifadeleri sabit olmalı (literal,
    parametre, sabit aritmetik). Kullanılan koşullar filtreden çıkarılır; aralık taramalarında NULL'lar
    anahtar aralığıyla dışarıda bırakılır. OR ve IN listeleri indeks kullanmaz.
32. **Join sırası FROM sırasıdır (left-deep);** join sıralaması optimize edilmez. Sağ girdi hash
    tablosuna alınır.
33. **WAL: tam sayfa redo günlüğü.** Commit, kirli sayfaları tam görüntü olarak + commit kaydıyla
    `.wal` dosyasına tek `write` ile ekler ve `os.fsync` yapar. Ana dosyaya sadece checkpoint yazar.
    Okumalar önce WAL indeksine (sayfa → ofset) bakar. Her çerçevenin CRC32'si WAL tuzunu (salt) da
    içerir; böylece sıfırlamadan önceki eski çerçeveler asla geçerli sayılmaz.
34. **Checkpoint sırası:** WAL'daki son sürümler ana dosyaya yazılır → ana dosya fsync → WAL aynı handle
    ile sıfırlanır (yeni salt'lı başlık + truncate + fsync). WAL silinmez/yeniden adlandırılmaz.
    Otomatik checkpoint 2000 çerçevede ve kapanışta yapılır.
35. **Recovery pager'dan önce çalışır:** Checkpoint ortasında çökme ana dosyada yırtık sayfa bırakabilir;
    recovery ana dosyayı açmadan önce commit edilmiş WAL çerçevelerini yeniden uygular, sonra WAL'ı
    sıfırlar. İlk geçersiz/eksik çerçevede tarama durur (yarım kuyruk atılır).
36. **Kilit:** `<db>.lock` dosyasının ilk baytı `msvcrt.locking(LK_NBLCK)` ile kilitlenir ve veritabanı
    açık kaldıkça tutulur. Kilit dosyanın varlığına değil, işletim sistemi kilidine dayanır; süreç
    ölünce kilit kendiliğinden bırakılır. Windows dışı sistemlerde (sadece taşınabilirlik için) aynı
    işi `fcntl.flock` yapar; bu modül sadece msvcrt yoksa ve tembel olarak yüklenir.
37. **Crash testi doğrulaması:** Çocuk süreç her COMMIT'ten sonra numara yazar; ebeveyn rastgele anda
    `kill()` (TerminateProcess) yapar. Sonra: bildirilen her transaction eksiksiz, numaralar kesintisiz,
    commit edilmemiş büyük transaction'dan hiç satır yok ve `check_integrity()` temiz olmalı. Farklı
    otomatik checkpoint eşikleriyle çökme checkpoint sırasında da test edilir.
38. **CLI çıktısı:** Sonuçlar kutulu tablo; sayılar sağa, metin sola hizalı; NULL "NULL" yazılır;
    EXPLAIN ham girintili ağaç olarak basılır. Hatalar stderr'e `Error: ...` olarak yazılır, işlem
    devam eder; betik modunda hata olduysa çıkış kodu 1'dir. İstem (prompt) sadece etkileşimli
    terminalde gösterilir. Hata konumları ifadenin kendisine görelidir.
39. **.import:** İlk satır sütun adlarıdır. Tablo yoksa tipler veriden çıkarılarak (INTEGER/REAL/TEXT)
    oluşturulur; boş hücre NULL'dır; tüm satırlar tek transaction'da eklenir. **.export** başlık satırı
    yazar, NULL boş hücre olur.
40. **Nokta komutları SQL ile çalışır** (`minidb_master` sorguları); böylece aynı kabuk hem yerel
    veritabanıyla hem TCP istemcisiyle çalışabilir.
41. **Diferansiyel test yapılandırılmış sorgu üretir:** Sorgular metin değil küçük nesneler (`Query`)
    olarak üretilir; uyuşmazlıkta otomatik küçültücü WHERE terimlerini, HAVING/LIMIT/DISTINCT/ORDER BY'ı
    ve veri satırlarını (ikiye bölerek) siler, çalıştırılabilir SQL betiği basar. Karşılaştırma: ORDER BY
    tüm çıktı sütunlarını kapsıyorsa birebir liste, değilse multiset + sıralama anahtarı dizisi; REAL
    değerler 1e-9 toleranslı; tamsayı/REAL tip farkı da hata sayılır.
42. **Diferansiyel test sonuçları:** Test paketindeki 2400 sorgunun yanında geliştirme sırasında ~80.000
    ek rastgele sorgu çalıştırıldı. Motor hatası bulunmadı; bulunan tek uyumsuzluk SQLite'ın sabit
    tamsayı ifadesini GROUP BY'da sıra numarası sayması oldu (belgelendi, üreteçten çıkarıldı, regresyon
    testi eklendi). Üretecin `--5` (yorum) üretme hatası da bu sırada bulundu.
43. **Benchmark'ta "indekssiz" sorgu `id + 0` ile yapılır:** İfade iki motorda da indeks eşleştiricisinden
    gizlenir ve tam taramaya zorlanır; aynı tablo üzerinde indeksli/indekssiz karşılaştırma yapılır.
44. **Ekleme (append) bölmesi:** En sağdaki yaprağın sonuna ekleme yapılırken taşma olursa sol düğüm
    dolu bırakılır, sadece yeni anahtar sağa gider (iç düğümlerde de aynısı). Artan rowid'lerle toplu
    yüklemede sayfalar ~%50 yerine ~%100 dolu olur (dosya boyutu yarıya indi, test edildi).
45. **Sunucu:** `ThreadingTCPServer`, istemci başına bir thread, sadece 127.0.0.1. Buffer pool thread-safe
    olmadığı için tüm veritabanı çağrıları tek global kilit (Condition) ile sıralanır. BEGIN ile açılan
    transaction onu açan istemciye aittir; diğer istemciler `busy_timeout` (varsayılan 5 sn) kadar bekler,
    sonra "database is busy" hatası alır. Bağlantısı kopan istemcinin açık transaction'ı geri alınır.
    Hata türleri JSON'da taşınır ve istemcide aynı istisna sınıfı yeniden oluşturulur.

## Bilinen sorunlar

Açık hata yok; skip/xfail ile işaretlenmiş test yok. Tasarımdan gelen sınırlamalar:

- Bir transaction belleğe sığmalıdır (no-steal; kirli sayfalar commit'e kadar diske yazılmaz).
- Tek yazar süreç; başka süreçten eşzamanlı okuma yok.
- Dosya hiç küçülmez (boş sayfalar tekrar kullanılır ama VACUUM yok).
- Join sırası FROM sırasıdır; OR ve IN koşulları indeks kullanmaz.
- Benchmark zamanlamaları aynı makinede koşudan koşuya ~1.7 kata kadar değişebiliyor.
