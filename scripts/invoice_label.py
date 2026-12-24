#!/usr/bin/env python3
"""Apply the user's EXISTING Gmail invoice labels (never creates labels) to filed invoice emails.
Usage: invoice_label.py [--backfill-ids] [--include-old] [--only-supplier NAME]
 default: label filed email records that have a message_id and no 'labeled' mark (new invoices only).
 --backfill-ids: fill message_id on older records (mailbox untouched); they are marked old and NOT labeled unless --include-old.
"""
import imaplib, re, sys, json, base64, hashlib, time
from invoice_common import *
import invoice_decide as D


def menc(s):
    out, buf = [], ''
    def flush():
        nonlocal buf
        if buf:
            out.append('&' + base64.b64encode(buf.encode('utf-16-be')).decode().rstrip('=').replace('/', ',') + '-')
            buf = ''
    for ch in s:
        if 0x20 <= ord(ch) <= 0x7e:
            flush(); out.append('&-' if ch == '&' else ch)
        else:
            buf += ch
    flush()
    return ''.join(out)


def mdec(x):
    def f(m):
        t = m.group(1)
        if t == '':
            return '&'
        t = t.replace(',', '/'); t += '=' * (-len(t) % 4)
        return base64.b64decode(t).decode('utf-16-be')
    return re.sub(r'&([^-]*)-', f, x)


def connect(readonly):
    l = open('/home/ami/.invoice-imap').read().split('\n')
    M = imaplib.IMAP4_SSL('imap.gmail.com')
    M.login(l[0].strip(), l[1].strip().replace(' ', ''))
    M.select('"[Gmail]/All Mail"', readonly=readonly)
    return M


def existing_labels(M):
    names = set()
    t, d = M.list()
    for line in d or []:
        s = line.decode('utf-8', 'replace') if isinstance(line, bytes) else str(line)
        m = re.search(r'"/" (?:"([^"]*)"|(\S+))\s*$', s)
        if m:
            names.add(mdec(m.group(1) or m.group(2)))
    return names


def subj(msg):
    from email.header import decode_header, make_header
    try:
        return str(make_header(decode_header(msg.get('Subject') or '')))
    except Exception:
        return msg.get('Subject') or ''


def label_wa_mail(hist, mp, dry):
    """Label the 'WhatsApp PDF |' copy (from wa-pdf-forward.py) of each filed WhatsApp invoice, once.
    Match only by MD5 of the PDF attachment == history 'shas'. Never ingests the mail as an invoice."""
    import email, datetime
    todo = [h for h in hist if h['source'] == 'whatsapp' and h['status'] == 'filed' and h.get('shas') and not h.get('mail_labeled')]
    res = {'wa_mail_labeled': 0, 'wa_mail_already': 0, 'wa_mail_skipped': []}
    if not todo:
        return res
    archive = mp.get('archive_filed_from_inbox', True)
    M = connect(dry)
    have = existing_labels(M)
    cache = {}
    for h in todo:
        label = mp.get('labels', {}).get(h['supplier']) or mp.get('default_label', 'חשבוניות')
        if label not in have:
            res['wa_mail_skipped'].append(f"{h['item_id']}: התווית '{label}' לא קיימת")
            continue
        at = datetime.datetime.strptime(h['at'][:10], '%Y-%m-%d')
        q = 'subject:"WhatsApp PDF" has:attachment after:%s before:%s' % (
            (at - datetime.timedelta(days=14)).strftime('%Y/%m/%d'), (at + datetime.timedelta(days=2)).strftime('%Y/%m/%d'))
        M.literal = q.encode()
        t, d = M.uid('SEARCH', 'CHARSET', 'UTF-8', 'X-GM-RAW')
        hits = []
        for u in (d[0].split() if t == 'OK' and d and d[0] else []):
            if u not in cache:
                t2, md = M.uid('FETCH', u, '(X-GM-LABELS BODY.PEEK[])')
                part = next((x for x in md or [] if isinstance(x, tuple)), (b'', b''))
                msg = email.message_from_bytes(part[1])
                if not subj(msg).startswith('WhatsApp PDF |'):
                    cache[u] = None
                    continue
                md5s = {hashlib.md5(p.get_payload(decode=True) or b'').hexdigest() for p in msg.walk()
                        if p.get_content_type() == 'application/pdf' or (p.get_filename() or '').lower().endswith('.pdf')}
                body = next((p.get_payload(decode=True) or b'' for p in msg.walk() if p.get_content_type() == 'text/plain'), b'').decode('utf-8', 'replace')
                cache[u] = (md5s, body, part[0].decode('utf-8', 'replace'))
            if cache[u] and set(h['shas']) & cache[u][0]:
                hits.append(u)
        if len(hits) > 1:  # same PDF forwarded twice: keep only the mail naming this WhatsApp message id
            hits = [u for u in hits if h.get('message_id') and h['message_id'] in cache[u][1]]
        if len(hits) != 1:
            res['wa_mail_skipped'].append(f"{h['item_id']}: אין התאמת MD5 ודאית ({len(hits)})")
            continue
        u = hits[0]
        if re.search(r'[ (]"?' + re.escape(menc(label)) + r'"?[ )]', cache[u][2]):
            res['wa_mail_already'] += 1
            if not dry:
                h['mail_labeled'] = label
            continue
        if dry:
            res.setdefault('wa_mail_would_label', []).append(
                f"{h['item_id']} ({h['supplier']}) -> uid {u.decode()} '{label}' md5={h['shas'][0][:8]} id_in_body={bool(h.get('message_id') and h['message_id'] in cache[u][1])}")
            continue
        t, r = M.uid('STORE', u, '+X-GM-LABELS', '("' + menc(label) + '")')
        if t == 'OK':
            h['mail_labeled'] = label
            res['wa_mail_labeled'] += 1
            if archive:
                M.uid('STORE', u, '-X-GM-LABELS', '(\\Inbox)')
    M.logout()
    return res


def main():
    args = sys.argv[1:]
    if '--wa-mail-dry-run' in args:  # read-only (EXAMINE): no STORE, no history/state save
        print(json.dumps(label_wa_mail(load(HIST, []), D.supplier_map(), True), ensure_ascii=False))
        return
    only = args[args.index('--only-supplier') + 1] if '--only-supplier' in args else None
    hist = load(HIST, [])
    mp = D.supplier_map()
    res = {'backfilled': 0, 'labeled': 0, 'skipped': []}
    if '--backfill-ids' in args:
        M = connect(True)
        need = {h['item_id'] for h in hist if h['source'] == 'email' and not h.get('message_id')}
        M.literal = 'newer_than:120d'.encode()
        t, d = M.uid('SEARCH', 'CHARSET', 'UTF-8', 'X-GM-RAW')
        for u in d[0].split():
            t, md = M.uid('FETCH', u, '(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])')
            m = re.search(r'Message-ID:\s*(\S+)', md[0][1].decode('utf-8', 'replace'), re.I) if md and md[0] else None
            if not m:
                continue
            iid = 'email-' + hashlib.sha1(m.group(1).strip().encode()).hexdigest()[:10]
            if iid in need:
                for h in hist:
                    if h['item_id'] == iid:
                        h['message_id'] = m.group(1).strip()
                        h.setdefault('labeled', 'old')
                        res['backfilled'] += 1
        M.logout()
        save(HIST, hist)
    archive = mp.get('archive_filed_from_inbox', True)
    include_old = '--include-old' in args
    todo = [h for h in hist if h['status'] == 'filed' and h['source'] == 'email' and h.get('message_id')
            and (h.get('labeled') != 'old' or include_old)
            and (not h.get('labeled') or h.get('labeled') == 'old' or (archive and not h.get('archived')))
            and (not only or h['supplier'] == only)]
    if todo:
        M = connect(False)
        have = existing_labels(M)
        for h in todo:
            label = mp.get('labels', {}).get(h['supplier']) or mp.get('default_label', 'חשבוניות')
            need_label = (not h.get('labeled')) or h.get('labeled') == 'old'
            if need_label and label not in have:
                res['skipped'].append(f"{h['supplier']}: התווית '{label}' לא קיימת")
                continue
            t, d = M.uid('SEARCH', 'HEADER', 'Message-ID', '"' + h['message_id'].strip('<>') + '"')
            uids = d[0].split() if t == 'OK' and d and d[0] else []
            if not uids:
                res['skipped'].append(f"{h['supplier']}: המייל לא נמצא")
                continue
            if need_label:
                t, r = M.uid('STORE', uids[0], '+X-GM-LABELS', '("' + menc(label) + '")')
                if t == 'OK':
                    h['labeled'] = label
                    res['labeled'] += 1
                else:
                    continue
            if archive and h.get('labeled') and h.get('labeled') != 'old' and not h.get('archived'):
                t, r = M.uid('STORE', uids[0], '-X-GM-LABELS', '(\\Inbox)')
                if t == 'OK':
                    h['archived'] = True
                    res['archived'] = res.get('archived', 0) + 1
        M.logout()
        save(HIST, hist)
    try:  # WhatsApp-ingested invoices: label their 'WhatsApp PDF |' mail copy (MD5 match only)
        wr = label_wa_mail(hist, mp, False)
        res.update(wr)
        if wr['wa_mail_labeled'] or wr['wa_mail_already']:
            save(HIST, hist)
    except Exception as e:
        res['wa_mail_error'] = str(e)
    st = get_state()
    if st.get('card_approved'):
        M = connect(False)
        have = existing_labels(M)
        for c in list(st['card_approved']):
            if c['label'] not in have:
                res['skipped'].append(f"{c['name']}: התווית '{c['label']}' לא קיימת")
                continue
            t, d = M.uid('SEARCH', 'X-GM-THRID', str(c.get('thrid') or '0'))
            uids = d[0].split() if t == 'OK' and d and d[0] else []
            if not uids:
                res['skipped'].append(f"{c['name']}: השרשור לא נמצא")
                continue
            ok = True
            for u in uids:
                t1, _ = M.uid('STORE', u, '+X-GM-LABELS', '("' + menc(c['label']) + '")')
                t2, _ = M.uid('STORE', u, '-X-GM-LABELS', '(\\Inbox)')
                ok = ok and t1 == 'OK' and t2 == 'OK'
            if ok:
                st['card_approved'].remove(c)
                st['card_done'].append(dict(c, at=time.strftime('%Y-%m-%dT%H:%M:%S')))
                res['cards_filed'] = res.get('cards_filed', 0) + 1
        M.logout()
        save(STATE, st)
    print(json.dumps(res, ensure_ascii=False))


if __name__ == '__main__':
    main()
