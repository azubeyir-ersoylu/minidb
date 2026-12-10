# MiniDB – İlerleme

## Biten fazlar

- [x] Faz 1 – Pager ve dosya formatı (sayfa başlığı, LRU buffer pool, kirli sayfa takibi, free list, CRC32)

## Sıradaki adım

Faz 2 – Kayıt serileştirme (varint, değer tipleri, overflow sayfaları).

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

## Bilinen sorunlar

- Henüz yok.
