# Camora AI

Restorandagi mavjud kameralarga AI qaraydi. Mehmon kutib qolsa, kassada navbat yig'ilsa yoki oshpaz fartuksiz ishlasa, menejerga qisqa video bilan signal beradi.

- Onlayn demo (yozib olingan video): https://camora-ai.vercel.app

## Qanday ishlaydi

```
Kamera (RTSP yoki video) → odamni topish (D-FINE) → kuzatish → zona va qoidalar
   → AI tekshiruv (qwen3-vl, Ollama) → hodisa va klip → boshqaruv paneli, Telegram
```

| Qoida | Qachon signal beradi |
|---|---|
| Mehmon kutyapti | Stolga 2, 3 va 6 daqiqa hech kim kelmasa: ofitsiantlar guruhi, menejer, ega |
| Navbat | Kassa zonasida odam ko'payib, belgilangan vaqtdan oshsa |
| Kiyim qoidasi | Oshxonada xodim fartuksiz yoki ochiq shippakda bo'lsa |
| Chek yo'q | Mehmon o'tirib ketdi, kassada chek topilmadi |
| Ombor | Mahsulot chegaradan kam qolsa |

AI modellar kompyuterning o'zida ishlaydi, to'liq yozuv restorandan chiqmaydi. Yuz tanilmaydi.

## Ishga tushirish

Windows 11 va Python 3.13 da sinalgan. Kerak: [ffmpeg](https://ffmpeg.org) (signal klipi uchun), 8 GB RAM. [Ollama](https://ollama.com) ixtiyoriy: usiz ham dastur ishlaydi, lekin kiyim qoidasi ishlamaydi va navbat/kutish signallari AI qayta tekshiruvisiz chiqadi.

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python tools\model_yukla.py
ollama pull qwen3-vl:2b
Copy-Item .env.example .env
notepad .env
.\run.ps1
```

Qadamlar nima qiladi:

1. `pip install`: kutubxonalar (taxminan 0,5 GB joy oladi).
2. `model_yukla.py`: odam topuvchi modelni Hugging Face'dan `models/` papkasiga yuklaydi (41,5 MB).
3. `.env`: `DASHBOARD_PASSWORD` ga o'zingiz parol yozing. Bo'sh qolsa, panelga kirib bo'lmaydi.
4. `run.ps1`: dasturni ishga tushiradi. Panel: http://127.0.0.1:8000

Kamerasiz sinab ko'rish: `.env` da `CAMERA_SOURCE=0` noutbuk veb-kamerasini ochadi. Istalgan video faylni ham berish mumkin: `CAMERA_SOURCE=C:\video\zal.mp4`. Haqiqiy kamera Sozlamalar sahifasida IP manzil orqali ulanadi (4 tagacha).

Linux yoki macOS (sinalmagan): `run.ps1` o'rniga `python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`, `.env` da `OLLAMA_URL=http://127.0.0.1:11434`.

## Testlar

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -t .
```

## Holati

Hackathon uchun qurilgan MVP. Yozib olingan video, veb-kamera va RTSP sinov kamerasida tekshirilgan. Haqiqiy restoranda, haqiqiy IP-kamerada va haqiqiy kassa akkauntida hali sinalmagan. Kiyim qoidasi bitta videoda sinalgan: fartuk to'g'ri topildi, ochiq shippak jonli oqimda hali ishonchli emas.

## Texnologiyalar

Python, FastAPI, SQLite, OpenVINO, OpenCV, aiogram, Ollama. Modellar: D-FINE small (Hugging Face, Apache-2.0) va qwen3-vl:2b (Ollama).

## Ma'lum kamchiliklar

Yashirmaymiz, 30 kunlik sinovgacha yopiladigan ishlar:

- Telegram-bot yozilgan, lekin haqiqiy guruhda hali sinalmagan.
- Signal aniqligi o'lchanmagan: bitta videoda fartuksiz xodim to'g'ri topildi, ochiq shippak ba'zi kadrlarda o'tkazib yuboriladi.
- 4 kamera bitta kompyuterda sinalmagan. Kameralar bitta modelni navbat bilan ishlatadi, shuning uchun kamera qo'shilsa har biriga tushadigan kadr kamayadi (`tools/tezlik_olchov.py`).
- Bitta umumiy parol: rollar va harakatlar jurnali yo'q.
- Menejerga boradigan signal klipida yuzlar xiralashtirilmaydi. Demo videolarda xiralashtirilgan.
- Dastur o'zi ishga tushmaydi va kompyuter o'chsa xabar bermaydi.
