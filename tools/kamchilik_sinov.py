"""Qaysi kamchilikni qwen3-vl:2b ishonchli topadi: to'g'ri javobi ko'z bilan belgilangan kadrlarda sinov.
    python tools/kamchilik_sinov.py "oshxona kadr.mp4" """
import base64, json, pickle, sys, time
import cv2, httpx, numpy as np
D = pickle.load(open('data/demo/roles/det2.pkl', 'rb')); R, W, H, fps = D['rows'], D['W'], D['H'], D['fps']
T = {}
for i, r in enumerate(R):
    for t, b, s in r['people']: T.setdefault(t, []).append((i, b))
cap = cv2.VideoCapture(sys.argv[1]); F = {}
def frame(i):
    if i not in F: cap.set(1, i); F[i] = cap.read()[1]
    return F[i]
def cut(i, x1, y1, x2, y2): return frame(i)[int(max(0, y1)):int(min(H, y2)), int(max(0, x1)):int(min(W, x2))]
def pick(t, n): return [T[t][int(len(T[t]) * k)] for k in np.linspace(.1, .9, n)]
def feet(t, n):
    for i, b in pick(t, n):
        h = b[3] - b[1]
        if b[3] < H - 12: yield cut(i, b[0] - 10, b[3] - .2 * h, b[2] + 10, b[3] + .04 * h)
def head(t, n, k=.24):
    for i, b in pick(t, n):
        h = b[3] - b[1]; yield cut(i, b[0] - 10, b[1] - .06 * h, b[2] + 10, b[1] + k * h)
cl = httpx.Client(timeout=60)
def ask(img, q, key):
    m = max(img.shape[:2]); s = 640 / m if m > 640 else max(1, 320 / m); img = cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
    j = base64.b64encode(cv2.imencode('.jpg', img, [1, 92])[1].tobytes()).decode()
    r = cl.post('http://127.0.0.1:11435/api/chat', json={'model': 'qwen3-vl:2b', 'stream': False, 'keep_alive': '20m', 'options': {'temperature': 0, 'num_ctx': 2048, 'num_predict': 16},
        'messages': [{'role': 'user', 'images': [j], 'content': q}, {'role': 'assistant', 'content': '</think>\n\n{"%s":' % key}]}).json()['message']['content']
    return r.lower().replace('{"%s":' % key, '').strip()
drawer = lambda ts: [cut(int(t * fps), 0, 760, 560, 1180) for t in ts]
near = lambda ts: [cut(int(t * fps), 120, 880, 460, 1180) for t in ts]
OPEN_T, SHUT_T = [27.3, 28, 29, 29.8, 30.5, 31.3, 32, 32.8, 33.4, 38.4, 39], [34.6, 35, 35.5, 36, 36.4, 37, 37.4, 41, 41.6]
SETS2 = {
 'oyoq': ({'shippak': [*feet(8, 10)], 'yopiq': [*feet(9, 6), *feet(13, 5), *feet(14, 5)]}, [
    ('Photo of feet on a tiled floor. Are the toes or the top of the foot uncovered by the shoe? Answer only JSON with key uncovered (true or false).', 'uncovered'),
    ('Photo of a kitchen worker\'s feet. Shoe color and kind? Answer only JSON with key shoe (short text).', 'shoe'),
    ('Photo of feet. Do the shoes fully cover the feet like sneakers or boots? Answer only JSON with key covered (true or false).', 'covered')]),
 'tortma': ({'ochiq': near(OPEN_T), 'yopiq': near(SHUT_T)}, [
    ('Photo of wooden furniture under a counter. Can you see the inside of a pulled-out drawer? Answer only JSON with key inside (true or false).', 'inside'),
    ('Is the drawer fully closed, flush with the furniture? Answer only JSON with key closed (true or false).', 'closed')]),
}
SETS = {
 'oyoq': ({'shippak': [*feet(8, 10)], 'yopiq': [*feet(9, 6), *feet(13, 5), *feet(14, 5)]}, [
    ('Photo of a kitchen worker\'s feet. Are the shoes open-toed slippers or sandals? Answer only JSON with key open (true or false).', 'open'),
    ('Photo of feet. What footwear is it? type: "slippers", "sandals", "closed shoes". Answer only JSON with key type.', 'type')]),
 'bosh': ({'yopiq': [*head(9, 6), *head(13, 4), *head(14, 4), *head(8, 6), *head(10, 6), *head(1015, 4, .25)], 'ochiq': [*head(1016, 8, .42), *head(1018, 6, .42), *head(1022, 3, .42)]}, [
    ('Photo of a person\'s head. Is the person wearing a cap, hat, scarf or other head covering? Answer only JSON with key covered (true or false).', 'covered'),
    ('What is on this person\'s head? "hat", "scarf", "nothing". Answer only JSON with key head.', 'head')]),
 'tortma': ({'ochiq': drawer([27.3, 28, 29, 29.8, 30.5, 31.3, 32, 32.8, 33.4, 38.4, 39]), 'yopiq': drawer([34.6, 35, 35.5, 36, 36.4, 37, 37.4, 41, 41.6])}, [
    ('Photo of a shop counter. Is the wooden drawer under the counter pulled out (open)? Answer only JSON with key open (true or false).', 'open'),
    ('Look at the drawer under the cash counter. State: "open" or "closed". Answer only JSON with key drawer.', 'drawer')]),
}
for n, (g, qs) in (SETS2 if '2' in sys.argv[2:] else SETS).items():
    for q, k in qs:
        for lab, im in g.items():
            t = time.time(); a = [ask(x, q, k)[:14] for x in im]; c = {}
            for x in a: c[x] = c.get(x, 0) + 1
            print(f'{n}/{k} haqiqatda={lab} ({len(im)} kadr, {(time.time()-t)/max(1,len(im)):.1f}s): {c}', flush=True)
