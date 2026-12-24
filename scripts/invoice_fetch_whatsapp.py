#!/usr/bin/env python3
"""Fetch PDF/image invoice candidates from WhatsApp (WAHA) into the inbox queue.
Usage: invoice_fetch_whatsapp.py [BACKFILL_DAYS=3]   (used only for chats with no watermark yet)
"""
import sys, json, hashlib, sqlite3, os, re, time
from invoice_common import *

STORE = os.environ.get('WAHA_NOWEB_STORE_PATH', '/home/ami/waha-sessions/noweb/default/store.sqlite3')
KW = re.compile(r'חשבונית|קבלה|invoice|receipt|חיוב|לתשלום', re.I)
WA_STATE = Path('/home/ami/Ami/state/whatsapp-event-agent-state.json')
# Shared with the WhatsApp event agent (waha-poll.mjs, wa-pdf-forward.py): chats skipped completely.
# Missing/broken file = nothing excluded (error logged to stderr -> agent.log). Added 2026-12-24.
EXCLUDED_FILE = os.environ.get('WA_EXCLUDED_CHATS_FILE', str(Path(__file__).resolve().parent.parent / 'config' / 'whatsapp-excluded-chats.json'))
LID_PN = {}  # @lid -> phone number, filled by chat_ids() from /lids


def load_excluded():
    ids = set()
    try:
        for c in json.loads(Path(EXCLUDED_FILE).read_text('utf-8')).get('excluded_chats') or []:
            for i in c.get('ids') or []:
                if isinstance(i, str) and '@' in i:
                    ids.add(i)
                    num, dom = i.split('@', 1)
                    if dom == 'c.us': ids.add(num + '@s.whatsapp.net')
                    if dom == 's.whatsapp.net': ids.add(num + '@c.us')
    except Exception as e:
        print(f'ERROR: excluded-chats config not loaded ({EXCLUDED_FILE}): {e}', file=sys.stderr)
    return ids


def is_excluded(cid, excluded):
    if cid in excluded:
        return True
    num, _, dom = cid.partition('@')
    if dom == 'lid' and LID_PN.get(cid):
        num = LID_PN[cid]
    elif dom not in ('c.us', 's.whatsapp.net'):
        return False
    return f'{num}@c.us' in excluded or f'{num}@s.whatsapp.net' in excluded or any(LID_PN.get(x) == num for x in excluded if x.endswith('@lid'))


def paged(path, n=500):
    out, off = [], 0
    while True:
        b = wa('GET', path, params={'limit': n, 'offset': off}).json() or []
        out += b
        if len(b) < n:
            return out
        off += n


def chat_ids():
    # Primary: WAHA API (/chats/overview, paginated; default page is only 20).
    # Fallback: NOWEB store.sqlite3 (frozen since 2026-07-24), used only if the API fails.
    store = []
    try:
        db = sqlite3.connect(f'file:{STORE}?mode=ro', uri=True)
        store = [r[0] for r in db.execute('SELECT id FROM chats') if r[0]]
        db.close()
    except Exception:
        pass
    try:
        api = [c['id'] if isinstance(c['id'], str) else c['id'].get('_serialized') for c in paged(f'/api/{SESSION}/chats/overview')]
    except Exception:
        api = []
    if not api:
        return store
    # Same contact as @lid (API) vs @s.whatsapp.net/@c.us (store): keep the store id so its watermark still applies.
    try:
        pn = {x['lid']: x['pn'].split('@')[0] for x in paged(f'/api/{SESSION}/lids', 5000) if x.get('lid') and x.get('pn')}
    except Exception:
        pn = {}
    LID_PN.update(pn)
    known = set(store)
    by_num = {s.split('@')[0]: s for s in store if s.endswith(('@s.whatsapp.net', '@c.us'))}
    ids = []
    for cid in api:
        if cid and cid not in known:
            num = pn.get(cid) if cid.endswith('@lid') else (cid.split('@')[0] if cid.endswith('@c.us') else None)
            cid = by_num.get(num, cid)
        if cid and cid not in ids:
            ids.append(cid)
    return ids


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    st = get_state()
    me = self_chat_id()
    muted = set((load(WA_STATE, {}) or {}).get('muted_chat_ids', []))
    sent_ids = set(st.get('agent_sent_ids', [])) | set(st.get('notified', {}).keys())
    excluded = load_excluded()
    ids = chat_ids()
    if me and me not in ids:
        ids.append(me)
    now = int(time.time())
    added = errors = scanned = skipped_excluded = 0
    for cid in ids:
        if cid != me and is_excluded(cid, excluded):
            skipped_excluded += 1
            continue
        if cid in muted or cid.endswith('@newsletter') or cid == 'status@broadcast':
            continue
        wm = st['wa_watermarks'].get(cid, now - days * 86400)
        try:
            msgs = wa('GET', f'/api/{SESSION}/chats/{cid}/messages', params={'limit': 100, 'downloadMedia': 'true', 'filter.timestamp.gte': wm + 1}, timeout=180).json()
        except Exception:
            errors += 1
            continue
        scanned += 1
        top = wm
        for m in msgs or []:
            ts = m.get('timestamp') or 0
            top = max(top, ts)
            mid = m.get('id') if isinstance(m.get('id'), str) else (m.get('id') or {}).get('_serialized', '')
            if not m.get('hasMedia'):
                continue
            if m.get('fromMe') and cid != me:
                continue
            if mid in sent_ids or short_id(mid) in sent_ids or str(m.get('body') or '').startswith('חשבונית לבדיקה'):
                continue
            media = m.get('media') or {}
            mt = (media.get('mimetype') or '').lower()
            fname = media.get('filename') or ''
            caption = m.get('body') or ''
            is_pdf = 'pdf' in mt or fname.lower().endswith('.pdf')
            is_img = mt.startswith('image/') and 'webp' not in mt
            if not (is_pdf or (is_img and (cid == me or KW.search(caption + fname)))):
                continue
            url = media.get('url')
            if not url:
                continue
            url = re.sub(r'^https?://[^/]+', WAHA, url)
            try:
                data = wa('GET', url[len(WAHA):], timeout=120).content
            except Exception:
                errors += 1
                continue
            if len(data) < 4000:
                continue
            item_id = 'wa-' + hashlib.sha1(mid.encode()).hexdigest()[:10]
            d = INBOX / item_id
            d.mkdir(parents=True, exist_ok=True)
            ext = '.pdf' if is_pdf else ('.png' if 'png' in mt else '.jpg')
            name = safe(Path(fname).stem or item_id) + ext
            (d / name).write_bytes(data)
            (d / 'body.txt').write_text(caption, 'utf-8')
            save(d / 'meta.json', {'item_id': item_id, 'source': 'whatsapp', 'chat': cid, 'from': m.get('from'),
                                   'caption': caption, 'date': time.strftime('%Y-%m-%d', time.localtime(ts)) if ts else None,
                                   'files': [name], 'message_id': mid})
            added += 1
        st['wa_watermarks'][cid] = top
    save(STATE, st)
    print(json.dumps({'ok': True, 'chats_scanned': scanned, 'added': added, 'errors': errors, 'excluded_skipped': skipped_excluded}))


if __name__ == '__main__':
    main()
