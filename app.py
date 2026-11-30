import os, sys, subprocess, tempfile, wave
import numpy as np
from fastapi import FastAPI, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from huggingface_hub import snapshot_download

P = snapshot_download('HisnLabs/tajweed-v2')
sys.path.insert(0, P)
import inference, imam
from quran_transcript import Aya

app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=['*'], allow_methods=['*'], allow_headers=['*'])

def g(r, k, d=None):
    return r.get(k, d) if isinstance(r, dict) else getattr(r, k, d)

def load_wav(path):
    with wave.open(path, 'rb') as w:
        a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    return a

@app.get('/')
def root():
    return {'ok': True}

@app.post('/check')
async def check(file: UploadFile = File(...), surah: int = Form(...), ayah: int = Form(...), strict: int = Form(0)):
    d = tempfile.mkdtemp()
    src = os.path.join(d, 'in'); wav = os.path.join(d, 'a.wav')
    open(src, 'wb').write(await file.read())
    subprocess.run(['ffmpeg', '-y', '-i', src, '-ac', '1', '-ar', '16000', '-t', '30', wav],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    words = Aya(surah, ayah).get().uthmani.split()
    audio = load_wav(wav)
    heard, probs, times = inference.hear(audio, riwaya='hafs')
    ref = imam.recited(words, heard, riwaya='hafs')
    out = []
    for r in imam.listen(ref, heard, heard_probs=probs, heard_times=times,
                         min_prob=0.3, min_prob_jali=0.7, langs=('ar',)):
        notes = []
        for n in (g(r, 'notes') or []):
            m = g(n, 'msg')
            notes.append(m.get('ar') if isinstance(m, dict) else str(m))
        ok = bool(g(r, 'ok', True))
        out.append({'word': g(r, 'word'), 'ok': ok, 'notes': notes})
    return {'words': out, 'expected': len(words)}
