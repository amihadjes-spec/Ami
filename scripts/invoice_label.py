#!/usr/bin/env python3
"""Apply the user's EXISTING Gmail invoice labels (never creates labels) to filed invoice emails.
Usage: invoice_label.py [--backfill-ids] [--include-old] [--only-supplier NAME]
 default: label filed email records that have a message_id and no 'labeled' mark (new invoices only).
 --backfill-ids: fill message_id on older records (mailbox untouched); they are marked old and NOT labeled unless --include-old.
 --wa-mail-dry-run: read-only list of 'WhatsApp PDF |' mail matches.
 --purge-filed-once [--dry-run]: one-time cleanup of filed/ (read-only IMAP): delete a file only when its MD5
   equals an attachment of the record's mail and that mail carries a חשבוניות label. Unmatched files stay.
Gmail is the archive: after a successful label (STORE OK) the record's files are deleted from filed/
(never inbox/ or pending/) and the record is marked files_purged. WhatsApp records: only after mail_labeled.
Each run also deletes rejected/ files older than REJECTED_KEEP_DAYS.
"""
import imaplib, re, sys, json, base64, hashlib, time
from invoice_common import *
import invoice_decide as D

REJECTED_KEEP_DAYS = 30


def _in_filed(f):
    p = Path(f).resolve()
    return FILED.resolve() in p.parents


def _rm_empty_dirs(p, root):
    p, root = Path(p).resolve(), Path(root).resolve()
    while p != root and root in p.parents:
        try:
            p.rmdir()
        except OSError:
            return
        p = p.parent


def purge_files(h, res, only=None):
    """Delete the record's files from filed/ (never inbox/ or pending/). only=set of paths limits it.
    Marks files_purged when no file of the record is left under filed/."""
    for f in h.get('files') or []:
        if not _in_filed(f) or (only is not None and f not in only):
            continue
        try:
            Path(f).unlink()
            res['files_purged'] = res.get('files_purged', 0) + 1
            _rm_empty_dirs(Path(f).parent, FILED)
        except FileNotFoundError:
            pass
    if not any(_in_filed(f) and Path(f).exists() for f in h.get('files') or []):
        h['files_purged'] = time.strftime('%Y-%m-%dT%H:%M:%S')


def purge_rejected(res):
    if not REJECTED.exists():
        return
    cut = time.time() - REJECTED_KEEP_DAYS * 86400
    for p in sorted(REJECTED.rglob('*'), reverse=True):
        try:
            if p.is_file() and p.stat().st_mtime < cut:
                p.unlink()
                res['rejected_purged'] = res.get('rejected_purged', 0) + 1
                _rm_empty_dirs(p.parent, REJECTED)
        except OSError:
            pass


def msg_labels(hdr):
    m = re.search(r'X-GM-LABELS \((.*?)\)(?: |$|BODY|UID)', hdr)
    if not m:
        return set()
    return {mdec(a or b) for a, b in re.findall(r'"((?:[^"\\]|\\.)*)"|([^\s()"]+)', m.group(1))}


def att_md5s(msg):
    return {hashlib.md5(p.get_payload(decode=True) or b'').hexdigest() for p in msg.walk()
            if not p.is_multipart() and (p.get_filename() or p.get_content_maintype() not in ('text', 'multipart'))}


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
        # no upper bound: the mail copy may be forwarded later than filing (backfill); MD5 is the match
        q = 'subject:"WhatsApp PDF" has:attachment after:%s' % (at - datetime.timedelta(days=14)).strftime('%Y/%m/%d')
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
                purge_files(h, res)
            continue
        if dry:
            res.setdefault('wa_mail_would_label', []).append(
                f"{h['item_id']} ({h['supplier']}) -> uid {u.decode()} '{label}' md5={h['shas'][0][:8]} id_in_body={bool(h.get('message_id') and h['message_id'] in cache[u][1])}")
            continue
        t, r = M.uid('STORE', u, '+X-GM-LABELS', '("' + menc(label) + '")')
        if t == 'OK':
            h['mail_labeled'] = label
            res['wa_mail_labeled'] += 1
            purge_files(h, res)
            if archive:
                M.uid('STORE', u, '-X-GM-LABELS', '(\\Inbox)')
    M.logout()
    return res


def purge_filed_once(hist, dry):
    """Read-only IMAP. Delete a filed/ file only if its MD5 matches an attachment of the record's own mail
    and that mail carries a חשבוניות label. Email records: mail by Message-ID. WhatsApp records (mail_labeled
    only): the 'WhatsApp PDF |' mail whose PDF MD5 is in shas."""
    import email, datetime
    res = {'deleted': 0, 'records_purged': 0, 'kept': 0, 'kept_files': [], 'would_delete': 0}
    M = connect(True)
    for h in hist:
        if h['status'] != 'filed' or h.get('files_purged'):
            continue
        files = [f for f in h.get('files') or [] if _in_filed(f) and Path(f).exists()]
        if not files:
            continue
        uids = []
        if h['source'] == 'email' and h.get('message_id'):
            t, d = M.uid('SEARCH', 'HEADER', 'Message-ID', '"' + h['message_id'].strip('<>') + '"')
            uids = d[0].split() if t == 'OK' and d and d[0] else []
        elif h['source'] == 'whatsapp' and h.get('mail_labeled') and h.get('shas'):
            at = datetime.datetime.strptime(h['at'][:10], '%Y-%m-%d')
            M.literal = ('subject:"WhatsApp PDF" has:attachment after:%s' % (at - datetime.timedelta(days=14)).strftime('%Y/%m/%d')).encode()
            t, d = M.uid('SEARCH', 'CHARSET', 'UTF-8', 'X-GM-RAW')
            uids = d[0].split() if t == 'OK' and d and d[0] else []
        ok_md5 = set()
        for u in uids:
            t, md = M.uid('FETCH', u, '(X-GM-LABELS BODY.PEEK[])')
            part = next((x for x in md or [] if isinstance(x, tuple)), None)
            if not part:
                continue
            msg = email.message_from_bytes(part[1])
            if h['source'] == 'whatsapp' and not subj(msg).startswith('WhatsApp PDF |'):
                continue
            md5s = att_md5s(msg)
            if h['source'] == 'whatsapp' and not (set(h['shas']) & md5s):
                continue
            if any(l == 'חשבוניות' or l.startswith('חשבוניות/') for l in msg_labels(part[0].decode('utf-8', 'replace'))):
                ok_md5 |= md5s
        hit = {f for f in files if hashlib.md5(Path(f).read_bytes()).hexdigest() in ok_md5}
        for f in files:
            if f not in hit:
                res['kept'] += 1
                res['kept_files'].append(f.replace(str(FILED) + '/', ''))
        if dry:
            res['would_delete'] += len(hit)
            continue
        if hit:
            r = {}
            purge_files(h, r, only=hit)
            res['deleted'] += r.get('files_purged', 0)
            res['records_purged'] += bool(h.get('files_purged'))
    M.logout()
    orphans = [str(p).replace(str(FILED) + '/', '') for p in FILED.rglob('*') if p.is_file()
               and str(p) not in {f for h in hist for f in h.get('files') or []}]
    res['orphans_not_in_history'] = orphans
    if not dry:
        save(HIST, hist)
    return res


def main():
    args = sys.argv[1:]
    if '--purge-filed-once' in args:
        print(json.dumps(purge_filed_once(load(HIST, []), '--dry-run' in args), ensure_ascii=False))
        return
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
                    purge_files(h, res)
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
        res['files_purged'] = res.get('files_purged', 0) + wr.get('files_purged', 0)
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
    purge_rejected(res)
    print(json.dumps(res, ensure_ascii=False))


if __name__ == '__main__':
    main()
