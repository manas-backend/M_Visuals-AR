# WebAR platforma (Stories AR muqobili)

Foydalanuvchi QR-kodni skanerlaydi → brauzer ochiladi → kamerani albomdagi rasmga qaratadi → rasm ustida video jonlanadi. Ilova o'rnatish shart emas.

## Tuzilishi
- `backend/main.py` — FastAPI: login (JWT), loyihalar, FFmpeg bilan video siqish, QR (SVG/PNG), ixtiyoriy Cloudflare R2
- `static/admin.html` — admin panel (rasmlar **brauzerning o'zida** `targets.mind` ga kompilyatsiya qilinadi)
- `static/viewer.html` — mijoz skayneri (MindAR + A-Frame, ko'p targetli)
- `static/vendor/` — MindAR 1.2.5 va A-Frame 1.5.0 (CDN ga bog'liq emas — QR-kodlar yillar o'tib ham ishlaydi)
- `deploy/` — Nginx va systemd sozlamalari

## Mahalliy ishga tushirish
```bash
pip install -r requirements.txt     # FFmpeg ham o'rnatilgan bo'lishi kerak
./run.sh                             # birinchi marta .env yaratadi
```
`.env` da `ADMIN_PASSWORD` ni o'zgartiring, so'ng http://localhost:8000/admin ni oching.

Telefonda sinash uchun HTTPS kerak (aks holda kamera ishlamaydi): `ngrok http 8000`, so'ng `.env` dagi `BASE_URL` ga ngrok manzilini yozing.

## Albom yaratish
1. Admin panelga kiring, albom nomini yozing.
2. Rasm va videolarni juftlab tashlang: `01.jpg` + `01.mp4`, `02.jpg` + `02.mp4` …
3. "Yuklash va tayyorlash" — rasmlar tahlil qilinadi, videolar serverda siqiladi (H.264, ~720p, faststart).
4. Ro'yxatdan QR-kodni (SVG — bosmaga, PNG) yuklab oling va albom muqovasiga joylang.
Bitta QR-kod butun albom uchun: skayner qaysi sahifa rasmini ko'rsa, o'sha videoni ochadi.

## Serverga joylash (Ubuntu VPS, 1–2 GB RAM)
```bash
sudo apt install -y python3-venv ffmpeg nginx certbot python3-certbot-nginx
sudo useradd -r -m webar && sudo mkdir /opt/webar && sudo chown webar: /opt/webar
# loyiha fayllarini /opt/webar ga ko'chiring, so'ng:
cd /opt/webar && python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env          # ADMIN_PASSWORD va BASE_URL
sudo cp deploy/webar.service /etc/systemd/system/ && sudo systemctl enable --now webar
sudo cp deploy/nginx.conf /etc/nginx/sites-available/ar.domen.uz   # domenni almashtiring
sudo ln -s /etc/nginx/sites-available/ar.domen.uz /etc/nginx/sites-enabled/ && sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d ar.domen.uz        # bepul HTTPS
```
Domenning A-yozuvi VPS IP manziliga qaratilgan bo'lishi kerak. `/opt/webar/data/` papkasini muntazam zaxiralang (baza + videolar).

## Cloudflare R2 (ixtiyoriy)
`.env` da `R2_*` o'zgaruvchilarini to'ldiring (`.env.example` ga qarang). Bucket uchun:
- ommaviy o'qish (custom domen yoki `r2.dev`) yoqing va uni `R2_PUBLIC_URL` ga yozing;
- CORS: `AllowedOrigins: ["*"]` (yoki o'z domeningiz), `AllowedMethods: ["GET","HEAD"]`, `AllowedHeaders: ["*"]`.
CORS bo'lmasa video AR sahnada ko'rinmaydi.

## Sozlash
- **Titrash:** URL ga `?cf=0.001&beta=1000` qo'shib sinang. `cf` ni kamaytirsangiz titrash kamayadi (kechikish ortadi), `beta` ni oshirsangiz kechikish kamayadi. Yaxshi qiymatni `viewer.html` ichidagi `FILTER_MIN_CF` / `FILTER_BETA` ga yozing.
- **Logotip:** `static/brand/logo.svg` ni o'zingiznikiga almashtiring.
- **Rasm tanlash:** rasm detalli va kontrastli bo'lsin; bir xil fonli, yorqin yoki yaltiroq (glyanets) sahifalar yomon taniladi.
- Cheklovlar `.env` da: `MAX_UPLOAD_MB` (300), `MAX_TARGETS` (100).
