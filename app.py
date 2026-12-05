# خادم فحص التلاوة لمتقن: يستقبل تسجيل آية واحدة ويعيد الكلمات المشكوك فيها
import os, sys, subprocess, tempfile, wave, time, json, threading
import numpy as np
from fastapi import FastAPI, UploadFile, File, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from huggingface_hub import snapshot_download

P = snapshot_download('HisnLabs/tajweed-v2')
sys.path.insert(0, P)
import inference, imam                      # من مستودع النموذج
from quran_transcript import Aya

app = FastAPI()
# حماية: لا يقبل الخادم طلبات الإرسال (POST) إلا من رابط متقن الرسمي (ونسخه الخاصة بالموقع نفسه).
# لإضافة رابط آخر: ضعي في إعدادات Render متغيرًا اسمه EXTRA_ORIGINS وقيمته الروابط مفصولة بفاصلة.
import re
from fastapi.responses import JSONResponse
OFFICIAL = re.compile(r'^https://([0-9a-f]{6,}--)?lustrous-palmier-855496\.netlify\.app$')
EXTRA = [o.strip().rstrip('/') for o in os.environ.get('EXTRA_ORIGINS', '').split(',') if o.strip()]

def origin_ok(o):
    return bool(o) and (bool(OFFICIAL.match(o)) or o.rstrip('/') in EXTRA)

@app.middleware('http')
async def guard(request: Request, call_next):
    if request.method == 'POST' and not origin_ok(request.headers.get('origin', '')):
        return JSONResponse({'error': 'forbidden'}, status_code=403)
    return await call_next(request)

app.add_middleware(CORSMiddleware, allow_origin_regex=OFFICIAL.pattern, allow_origins=EXTRA, allow_methods=['*'], allow_headers=['*'])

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


# ---- شركاء التسميع: قائمة المتاحين + إشارات المكالمة الصوتية + إشعارات الجوال (في الذاكرة) ----
try:
    from pywebpush import webpush, WebPushException
except Exception:
    webpush = None
    WebPushException = Exception

VAPID_PRIVATE = 'uFBFOOb6QbSuzMSnLN5khVzRhIYP37B4XzXJA2Jm4EM'
VAPID_SUB = 'https://mutqin-checker.onrender.com'

PEERS = {}      # id -> {name, wants, ts}
SIG = {}        # id -> [رسائل ننتظر تسليمها]
SUBS = {}       # id -> اشتراك الإشعارات
LASTPUSH = {}   # id -> وقت آخر إشعار أرسله هذا الشخص

class Sync(BaseModel):
    id: str
    name: str = ''
    wants: bool = False
    send: list = []

class PushSub(BaseModel):
    id: str
    sub: dict

def active(i, now):
    return i in PEERS and now - PEERS[i]['ts'] < 12

def push_to(ids, payload, ttl=60):
    if webpush is None or not ids:
        return
    def run():
        for i in ids:
            sub = SUBS.get(i)
            if not sub:
                continue
            try:
                webpush(subscription_info=sub, data=json.dumps(payload, ensure_ascii=False),
                        vapid_private_key=VAPID_PRIVATE, vapid_claims={'sub': VAPID_SUB}, ttl=ttl)
            except WebPushException as e:
                code = getattr(getattr(e, 'response', None), 'status_code', None)
                if code in (404, 410):
                    SUBS.pop(i, None)
            except Exception:
                pass
    threading.Thread(target=run, daemon=True).start()

@app.post('/push/sub')
def push_sub(p: PushSub):
    if str(p.sub.get('endpoint', '')).startswith('https://') and (len(SUBS) < 500 or p.id in SUBS):
        SUBS[p.id[:40]] = p.sub
    return {'ok': True}

# ---- تنبيه الفجر: إشعار يومي الساعة ٣:٥٠ بتوقيت جهاز كل مستخدمة (يصل والصفحة مغلقة) ----
ALARMS = {}     # id -> {sub, tz (دقائق شرق UTC), last (تاريخ آخر إرسال)}

class AlarmReq(BaseModel):
    id: str
    on: bool = True
    sub: dict = {}
    tz: int = 180

def alarm_due(now, tz, last):
    """صحيح إذا كان الوقت المحلي بين ٣:٥٠ و٤:٢٠ ولم يُرسل اليوم. يعيد (مستحق، مفتاح اليوم)"""
    loc = time.gmtime(now + tz * 60)
    m = loc.tm_hour * 60 + loc.tm_min
    key = '%d-%d-%d' % (loc.tm_year, loc.tm_mon, loc.tm_mday)
    return (230 <= m < 260 and last != key), key

def alarm_loop():
    while True:
        try:
            now = time.time()
            for i in list(ALARMS):
                a = ALARMS.get(i)
                if not a:
                    continue
                due, key = alarm_due(now, a['tz'], a.get('last'))
                if due:
                    a['last'] = key
                    sub = a['sub']
                    def run(i=i, sub=sub):
                        try:
                            webpush(subscription_info=sub, data=json.dumps({'title': '⏰ حان وقت التحضير', 'body': 'ختامه مسك وفي ذلك فليتنافس المتنافسون', 'tag': 'alarm'}, ensure_ascii=False),
                                    vapid_private_key=VAPID_PRIVATE, vapid_claims={'sub': VAPID_SUB}, ttl=1800)
                        except WebPushException as e:
                            code = getattr(getattr(e, 'response', None), 'status_code', None)
                            if code in (404, 410):
                                ALARMS.pop(i, None)
                        except Exception:
                            pass
                    if webpush is not None:
                        threading.Thread(target=run, daemon=True).start()
        except Exception:
            pass
        time.sleep(20)

threading.Thread(target=alarm_loop, daemon=True).start()

@app.post('/alarm')
def alarm(p: AlarmReq):
    k = p.id[:40]
    if not p.on:
        ALARMS.pop(k, None)
    elif str(p.sub.get('endpoint', '')).startswith('https://') and (len(ALARMS) < 1000 or k in ALARMS):
        old = ALARMS.get(k, {})
        ALARMS[k] = {'sub': p.sub, 'tz': max(-720, min(840, p.tz)), 'last': old.get('last')}
    return {'ok': True, 'n': len(ALARMS)}

# ---- تعليمات المسمِّعات على الأخطاء (لتحسين الفحص لاحقًا) ----
FB = []                                   # آخر الجلسات
FB_KEY = os.environ.get('FB_KEY', 'mutqin-fb-7391')   # مفتاح الاطلاع على السجل (غيّريه من إعدادات Render)
FB_FILE = os.path.join(tempfile.gettempdir(), 'feedback.jsonl')

@app.post('/feedback')
async def feedback(request: Request):
    try:
        d = json.loads((await request.body()).decode('utf-8'))
        rec = {'ts': int(time.time()), 'uid': str(d.get('uid', ''))[:40], 'p': int(d.get('p', 0)), 'sn': int(d.get('sn', 0)),
               'n': int(d.get('n', 0)), 'txt': str(d.get('txt', ''))[:4000],
               'items': [{'i': int(x.get('i', 0)), 'k': int(x.get('k', 0)), 't': str(x.get('t', ''))[:40],
                          'sys': str(x.get('sys', ''))[:6], 'mk': 1 if x.get('mk') else 0} for x in (d.get('items') or [])[:400]]}
    except Exception:
        return {'ok': False}
    FB.append(rec)
    del FB[:-3000]
    try:
        with open(FB_FILE, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass
    return {'ok': True}

@app.get('/feedback')
def feedback_get(key: str = '', raw: int = 0):
    if key != FB_KEY:
        return {'error': 'key'}
    if raw:
        return FB
    agg = {}
    for r in FB:
        for x in r['items']:
            k = '%d:%d:%d' % (r['p'], x['i'], x['k'])
            a = agg.setdefault(k, {'p': r['p'], 'ayah_idx': x['i'], 'word_idx': x['k'], 'word': x['t'], 'sys_flagged': 0, 'teacher_marked': 0, 'both': 0})
            f = x['sys'] in ('bad', 'doubt')
            a['sys_flagged'] += 1 if f else 0
            a['teacher_marked'] += x['mk']
            a['both'] += 1 if (f and x['mk']) else 0
    rows = sorted(agg.values(), key=lambda z: -(z['sys_flagged'] + z['teacher_marked']))
    return {'sessions': len(FB), 'words': rows[:300]}

@app.post('/sync')
def sync(s: Sync):
    now = time.time()
    me = s.id[:40]
    was = bool(PEERS.get(me, {}).get('wants')) and active(me, now)
    PEERS[me] = {'name': s.name[:30], 'wants': s.wants, 'ts': now}
    for m in s.send[:20]:
        to = str(m.get('to', ''))[:40]
        typ = str(m.get('type', ''))[:12]
        box = SIG.setdefault(to, [])
        if len(box) < 200:
            box.append({'from': me, 'name': s.name[:30], 'type': typ, 'data': m.get('data'), 'ts': now})
        if typ == 'offer' and not active(to, now):
            push_to([to], {'title': '📞 اتصال وارد', 'body': (s.name or 'إحدى الشريكات') + ' تتصل بك الآن، افتحي الصفحة', 'tag': 'call', 'call': 1}, ttl=45)
    if s.wants and not was and now - LASTPUSH.get(me, 0) > 300:
        LASTPUSH[me] = now
        push_to([i for i in list(SUBS) if i != me and not active(i, now)],
                {'title': '🫂 ' + (s.name or 'إحدى الشريكات') + ' ترغب بالتسميع', 'body': 'اضغطي لفتح الصفحة', 'tag': 'tas'})
    for k in [k for k, v in PEERS.items() if now - v['ts'] > 20]:
        PEERS.pop(k, None)
    for k in list(SIG):
        SIG[k] = [m for m in SIG[k] if now - m['ts'] < 60]
        if not SIG[k] and k != me:
            SIG.pop(k, None)
    out = SIG.pop(me, [])
    peers = [{'id': k, 'name': v['name']} for k, v in PEERS.items() if k != me and v['wants']]
    return {'peers': peers, 'signals': out}
