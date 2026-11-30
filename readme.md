# MindStudio AFK Boshqaruv (MindStudio_AFK_BOT)

Minecraft Java uchun AFK bot menejeri: bitta fayl (`app.py`), Flask + Socket.IO, to'liq o'zbekcha panel.
Muallif: MindStudio.

## Imkoniyatlar
- Bir nechta bot, har biri alohida ishga tushadi / to'xtaydi / qayta ulanadi / uziladi
- Harakat rejimlari: harakatsiz, ketma-ket, tasodifiy, koordinataga borish, **oddiy o'yinchi** (tabiiy harakat)
- **Avtomatik chat** (tasodifiy yoki ketma-ket xabarlar, `/buyruq` ham mumkin) va konsoldan qo'lda yozish
- Qayta ulanish limiti (0-20) va kutish vaqti; cheksiz sikl yo'q
- Jonli konsol: ulanish, chiqarilish sababi, xatolar, chat, harakat, qayta ulanish
- Parol bilan himoyalangan panel

## Qo'llab-quvvatlanadigan doira (halol ma'lumot)
- Faqat Java **1.20.4 (protokol 765)** va faqat **oflayn rejimdagi** serverlar (ViaVersion o'rnatilgan yangi serverlar ham ishlashi mumkin).
- Bedrock, litsenziyali (onlayn) akkaunt va boshqa Java versiyalari **yo'q**.
- Harakat to'g'ri chiziqda, yo'l qidirmaydi va to'siqlarni bilmaydi; qattiq anti-cheat botni orqaga qaytarishi mumkin.
- Paket raqamlari 1.20.4 uchun yozilgan, jonli serverda sinab ko'ring. Chat imzosiz yuboriladi.
- Faqat botlarga ruxsat beradigan serverlarda ishlating. Aternos cheklovlarini aylanib o'tish yo'q.

## Server manzilini sozlash (Aternos)
`app.py` tepasida:
```python
SERVER_HOST = os.environ.get("SERVER_HOST") or ""            # masalan: "serverim.aternos.me"
SERVER_PORT = int(os.environ.get("SERVER_PORT") or 25565)    # Aternos ko'rsatgan port
```
Manzil va portni shu yerga yozing yoki muhit o'zgaruvchisi sifatida bering. Hali bot bo'lmasa, birinchi ishga tushishda `MindBot01` ("oddiy o'yinchi" rejimi) avtomatik yaratiladi.

Aternos uchun:
1. Aternos panelida **Cracked** yoqilgan bo'lsin (aks holda "onlayn rejim" xatosi chiqadi).
2. Serverni avval Aternos saytidan o'zingiz yoqing; bot uni yoqmaydi.
3. Aternos o'yinchisiz serverni o'chirishi mumkin; urinishlar tugagach bot to'xtaydi.

## Muhit o'zgaruvchilari
| O'zgaruvchi | Majburiy | Tavsif |
|---|---|---|
| `DASHBOARD_PASSWORD` | ha | Panelga kirish paroli (uzun qiling). Qo'yilmasa, logda vaqtinchalik parol chiqadi |
| `SECRET_KEY` | tavsiya | Sessiya kaliti (Render o'zi yaratadi) |
| `SERVER_HOST`, `SERVER_PORT` | yo'q | Standart server manzili va porti |
| `BOT_NAME` | yo'q | Avtomatik bot nomi (standart `MindBot01`) |
| `DATA_FILE` | yo'q | Botlar fayli (standart `bots.json`) |
| `ALLOW_PRIVATE_HOSTS` | yo'q | `1` bo'lsa, lokal/ichki IP'larga ulanishga ruxsat |
| `PORT` | Render beradi | Veb-server porti |

## Lokal ishga tushirish
```
pip install -r requirements.txt
set DASHBOARD_PASSWORD=parolingiz        (Linux/macOS: export ...)
python app.py
```
Brauzerda http://localhost:5000 oching.

## GitHub'ga yuklash
```
git init
git add app.py requirements.txt render.yaml README.md
git commit -m "MindStudio AFK Boshqaruv"
git branch -M main
git remote add origin https://github.com/<foydalanuvchi>/<repo>.git
git push -u origin main
```
`bots.json` va parollarni hech qachon yuklamang. Chat xabarlariga parol yozmang: ular `bots.json` da oddiy matn bo'lib saqlanadi.

## Render'ga joylash
1. Render -> **New -> Blueprint** (`render.yaml` ishlatiladi) yoki **Web Service**.
2. Build: `pip install -r requirements.txt`
3. Start: `gunicorn -k gthread -w 1 --threads 100 -b 0.0.0.0:$PORT app:app` (worker aynan **1 ta** bo'lsin).
4. Environment: `DASHBOARD_PASSWORD`, kerak bo'lsa `SERVER_HOST`, `SERVER_PORT`, `BOT_NAME`.
5. Deploy tugagach Render havolasini oching va parol bilan kiring.

## 24/7 ishlash haqida ogohlantirish
Render bepul tarifi ~15 daqiqa veb-trafik bo'lmasa uxlaydi va bot ulanishlari uziladi; fayl tizimi vaqtinchalik (qayta deploydan so'ng `bots.json` o'chadi, bot esa `SERVER_HOST` orqali qayta yaratiladi). Doimiy ishlash uchun pullik doimiy instans + doimiy disk (`DATA_FILE=/data/bots.json`) yoki VPS kerak.
