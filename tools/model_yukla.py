"""Odam topuvchi modelni Hugging Face'dan yuklaydi (D-FINE small, Apache-2.0, 41,5 MB).  python tools/model_yukla.py"""
import urllib.request
from pathlib import Path
f = Path(__file__).resolve().parent.parent / 'models/dfine_s.onnx'
f.parent.mkdir(exist_ok=True)
if f.exists(): print('bor:', f)
else: urllib.request.urlretrieve('https://huggingface.co/onnx-community/dfine_s_coco-ONNX/resolve/main/onnx/model.onnx', f); print('yuklandi:', f, f.stat().st_size)
