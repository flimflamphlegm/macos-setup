#!/usr/bin/env python3
"""
jptag.py - give an album's tags Japanese + English titles and artists.

  Titles become:   <japanese> - <english>
  Album becomes:   <japanese> - <english>
  Artist becomes:  <japanese>; <english>  (Jellyfin shows these as two artists;
                   needs 'Use custom tag delimiter' on in the library settings)

Usage:
  python3 jptag.py "/Volumes/Lexapro/Some Album"
  python3 jptag.py --restore ~/jptag-backups/<backup>.json   # undo a run

Reads FLAC, MP3, OGG/Opus, M4A and anything else mutagen understands.
Looks up Japanese titles on MusicBrainz; falls back to typing them in.
Every run saves the old tags to ~/jptag-backups first.

Needs: python3 -m pip install --user --break-system-packages mutagen
"""
import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime

try:
    import mutagen
except ImportError:
    sys.exit("mutagen is missing. Install it with:\n"
             "  python3 -m pip install --user --break-system-packages mutagen")

AUDIO_EXT = {'.flac', '.mp3', '.ogg', '.oga', '.opus', '.m4a', '.mp4', '.aac',
             '.wma', '.ape', '.wv', '.aiff', '.aif', '.dsf', '.mpc', '.spx'}
TITLE_SEP = ' - '
ARTIST_JOIN = '; '          # Jellyfin splits artists on ';'
BACKUP_DIR = os.path.expanduser('~/jptag-backups')
UA = 'jptag/1.0 ( personal music library tagging script )'
JP = re.compile(r'[\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]')
MBID_KEYS = ('musicbrainz_artistid', 'musicbrainz_albumartistid')
TAG_KEYS = ('title', 'artist', 'albumartist', 'artists', 'album') + MBID_KEYS


def has_jp(s):
    return bool(JP.search(s or ''))


def ask(prompt, default=''):
    try:
        v = input(prompt).strip()
    except (KeyboardInterrupt, EOFError):
        print('\nCancelled, nothing written.')
        sys.exit(1)
    return v or default


def yes(prompt):
    return ask(prompt + ' [y/N] ').lower().startswith('y')


# ---------------------------------------------------------------- reading tags
def get(audio, key):
    try:
        v = audio.get(key)
    except Exception:
        v = None
    return [str(x) for x in v] if v else []


def num(s):
    m = re.match(r'\s*(\d+)', s or '')
    return int(m.group(1)) if m else None


def load_album(folder):
    tracks = []
    for name in sorted(os.listdir(folder)):
        if name.startswith('.') or os.path.splitext(name)[1].lower() not in AUDIO_EXT:
            continue
        path = os.path.join(folder, name)
        try:
            audio = mutagen.File(path, easy=True)
        except Exception as e:
            print(f'  ! could not read {name}: {e}')
            continue
        if audio is None:
            print(f'  ! unsupported file, skipped: {name}')
            continue
        if audio.tags is None:
            audio.add_tags()
        tracks.append({
            'path': path, 'name': name, 'audio': audio,
            'kind': type(audio).__name__,
            'title': (get(audio, 'title') or [os.path.splitext(name)[0]])[0],
            'artist': get(audio, 'artist'),
            'albumartist': get(audio, 'albumartist'),
            'album': (get(audio, 'album') or [''])[0],
            'disc': num((get(audio, 'discnumber') or [''])[0]) or 1,
            'track': num((get(audio, 'tracknumber') or [''])[0]),
            'catno': (get(audio, 'catalognumber') or [''])[0],
        })
    tracks.sort(key=lambda t: (t['disc'], t['track'] if t['track'] is not None else 9999, t['name']))
    return tracks


# ---------------------------------------------------------------- MusicBrainz
_last_call = [0.0]


def mb(endpoint, **params):
    params['fmt'] = 'json'
    url = 'https://musicbrainz.org/ws/2/' + endpoint + '?' + urllib.parse.urlencode(params)
    for attempt in range(5):
        wait = 1.1 - (time.time() - _last_call[0])   # MusicBrainz allows ~1 request/second
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': 'application/json'})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (429, 503):
                time.sleep(2 + 2 * attempt)
                continue
            print(f'  ! MusicBrainz error {e.code}')
            return None
        except (urllib.error.URLError, TimeoutError):
            time.sleep(2 + 2 * attempt)
    print('  ! MusicBrainz is not responding right now')
    return None


def lucene(s):
    return '"' + re.sub(r'([\\"])', r'\\\1', s) + '"'


def credit_name(credits):
    return ''.join(c.get('name', '') + c.get('joinphrase', '') for c in credits or []).strip()


def search(album, artist, folder, catno):
    queries = []
    cats = {catno} if catno else set()
    for m in re.finditer(r'(?:[\[{(]|catalog#\s*)([A-Za-z]{2,6}-?\d{2,6}[A-Za-z]?)', folder, re.I):
        cats.add(m.group(1))
    for c in cats:
        queries.append('catno:' + lucene(c))
    if album and artist:
        queries.append(f'release:{lucene(album)} AND artist:{lucene(artist)}')
    if album:
        queries.append(f'release:{lucene(album)}')
    seen, results = set(), []
    for q in queries:
        data = mb('release/', query=q, limit=8) or {}
        for r in data.get('releases', []):
            if r['id'] not in seen and int(r.get('score', 0)) >= 60:
                seen.add(r['id'])
                results.append(r)
        if len(results) >= 8:
            break
    # Japanese-script releases first, then by search score
    results.sort(key=lambda r: (not has_jp(r.get('title')), -int(r.get('score', 0))))
    return results[:10]


def related(rel, want_pseudo):
    for x in rel.get('relations', []) or []:
        if x.get('type') == 'transl-tracklisting' and 'release' in x:
            other = x['release']
            is_pseudo = (other.get('status') or '').lower() == 'pseudo-release'
            if is_pseudo == want_pseudo or other.get('status') is None:
                return other['id']
    return None


def fetch(rel_id):
    """Returns (original_release, pseudo_release_or_None)."""
    inc = 'recordings+artist-credits+release-rels'
    rel = mb('release/' + rel_id, inc=inc)
    if not rel:
        return None, None
    pseudo = None
    if (rel.get('status') or '').lower() == 'pseudo-release':
        pseudo, orig = rel, related(rel, want_pseudo=False)
        rel = mb('release/' + orig, inc=inc) if orig else None
    elif related(rel, want_pseudo=True):
        pseudo = mb('release/' + related(rel, want_pseudo=True), inc=inc)
    return rel, pseudo


def flat(rel):
    return [(m.get('position', 1), t.get('position'), t.get('title', ''))
            for m in (rel or {}).get('media', []) for t in (m.get('tracks') or [])]


def english_artist(rel, current):
    if current and not has_jp(current):
        return current
    credits = rel.get('artist-credit') or []
    if not credits:
        return ''
    a = credits[0].get('artist', {})
    data = mb('artist/' + a['id'], inc='aliases') or {}
    en = [x for x in data.get('aliases', []) if (x.get('locale') or '').startswith('en')]
    en.sort(key=lambda x: not x.get('primary'))
    if en:
        return en[0]['name']
    sort = a.get('sort-name', '')
    return ' '.join(reversed([p.strip() for p in sort.split(',')])) if ',' in sort else sort


# ---------------------------------------------------------------- building new tags
def combine(jp, en):
    jp, en = (jp or '').strip(), (en or '').strip()
    if not jp:
        return None
    if not en or has_jp(en) or en.lower() == jp.lower():
        return jp
    return f'{jp}{TITLE_SEP}{en}'


def english_part(t, pseudo_title=''):
    return t['title'] if not has_jp(t['title']) else (pseudo_title or '')


def from_musicbrainz(tracks, album, artist, folder):
    print('\nSearching MusicBrainz...')
    results = search(album, artist, os.path.basename(folder), tracks[0]['catno'])
    if not results:
        print('  Nothing found.')
        return None
    print()
    for i, r in enumerate(results, 1):
        tag = ' [romaji version, will use the original]' if (r.get('status') or '').lower() == 'pseudo-release' else ''
        cat = ', '.join(sorted({l.get('catalog-number') for l in r.get('label-info', []) if l.get('catalog-number')}))
        print(f"  {i}. {r.get('title')} - {credit_name(r.get('artist-credit'))}"
              f"  ({r.get('date', '?')}, {r.get('country', '?')}, {r.get('track-count', '?')} tracks"
              f"{', ' + cat if cat else ''}){tag}")
    pick = ask(f'\nWhich release? [1-{len(results)}, enter = none]: ')
    if not pick.isdigit() or not 1 <= int(pick) <= len(results):
        return None
    rel, pseudo = fetch(results[int(pick) - 1]['id'])
    if not rel:
        print('  Could not load that release.')
        return None
    mbt, ps = flat(rel), flat(pseudo)
    if len(mbt) == len(tracks):
        pairs = list(zip(tracks, mbt))
    else:
        print(f'  ! release has {len(mbt)} tracks, folder has {len(tracks)}; matching by disc/track number')
        by_num = {(d, p): x for x in mbt for d, p in [(x[0], x[1])]}
        pairs = [(t, by_num.get((t['disc'], t['track']))) for t in tracks]
    ps_by = {(d, p): title for d, p, title in ps}
    plan = {}
    for t, m in pairs:
        if m:
            plan[t['path']] = combine(m[2], english_part(t, ps_by.get((m[0], m[1]), '')))
    jp_artist = credit_name(rel.get('artist-credit'))
    cur = (tracks[0]['albumartist'] or tracks[0]['artist'] or [''])[0]
    artists = None
    if has_jp(jp_artist):
        en = english_artist(rel, cur)
        artists = [jp_artist] + ([en] if en and en.lower() != jp_artist.lower() else [])
    else:
        print(f'  (MusicBrainz artist name "{jp_artist}" is not in Japanese; you can type it next)')
    album_new = None
    cur_album = tracks[0]['album']
    if has_jp(rel.get('title')):
        en = cur_album if not has_jp(cur_album) else (pseudo or {}).get('title', '')
        album_new = combine(rel['title'], en)
    else:
        print(f'  (MusicBrainz album title "{rel.get("title")}" is not in Japanese; you can type it next)')
    return plan, artists, album_new


def manual(tracks, plan=None):
    plan = dict(plan or {})
    print('\nType the Japanese title for each track (enter = leave it as is).')
    for i, t in enumerate(tracks, 1):
        if plan.get(t['path']):
            continue
        print(f"  {i:02d}. {t['title']}")
        jp = ask('      Japanese: ')
        if not jp:
            continue
        en = english_part(t) or ask('      English:  ')
        plan[t['path']] = combine(jp, en)
    return plan


def manual_artist(tracks):
    cur = (tracks[0]['albumartist'] or tracks[0]['artist'] or [''])[0]
    jp = ask(f'\nJapanese artist name for "{cur}" (enter = leave as is): ')
    if not jp:
        return None
    en = cur if not has_jp(cur) else ask('English artist name: ')
    return [jp] + ([en] if en else [])


def manual_album(tracks, folder):
    cur = tracks[0]['album'] or os.path.basename(folder)
    jp = ask(f'\nJapanese album title for "{cur}" (enter = leave as is): ')
    if not jp:
        return None
    en = cur if not has_jp(cur) else ask('English album title: ')
    return combine(jp, en)


# ---------------------------------------------------------------- preview / write
def preview(tracks, plan, artists, album_new):
    print('\n' + '=' * 70)
    if album_new and album_new != tracks[0]['album']:
        print(f"  Album: {tracks[0]['album']}\n      -> {album_new}\n")
    else:
        print(f"  Album: {tracks[0]['album']}   (unchanged)\n")
    for i, t in enumerate(tracks, 1):
        new = plan.get(t['path'])
        if new and new != t['title']:
            print(f"  {i:02d}. {t['title']}\n      -> {new}")
        else:
            print(f"  {i:02d}. {t['title']}   (unchanged)")
    if artists:
        print(f"\n  Artist: {'; '.join(tracks[0]['artist'])}\n      -> {' + '.join(artists)}  (separate artists)")
    print('=' * 70)


def write(tracks, plan, artists, album_new, folder):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    safe = re.sub(r'[^\w\-. ]', '_', os.path.basename(folder))[:80]
    backup = os.path.join(BACKUP_DIR, f'{safe}-{stamp}.json')
    json.dump({t['path']: {k: get(t['audio'], k) for k in TAG_KEYS} for t in tracks},
              open(backup, 'w'), ensure_ascii=False, indent=1)
    old_main = tracks[0]['albumartist'] or tracks[0]['artist']
    changed = 0
    for t in tracks:
        a, dirty = t['audio'], False
        new = plan.get(t['path'])
        if new and new != t['title']:
            a['title'] = [new]
            dirty = True
        if album_new and album_new != t['album']:
            a['album'] = [album_new]
            dirty = True
        if artists:
            value = [ARTIST_JOIN.join(artists)]
            for key in ('artist', 'albumartist', 'artists'):
                cur = get(a, key)
                # only replace the main artist; leave tracks with guests/other artists alone
                if cur and (cur == old_main or cur == t['artist'] == tracks[0]['artist'] or cur == value):
                    try:
                        a[key] = value
                        dirty = True
                    except Exception:
                        pass
            # a single MusicBrainz artist ID makes Jellyfin merge both names into one artist
            for key in MBID_KEYS:
                try:
                    if get(a, key):
                        del a[key]
                        dirty = True
                except Exception:
                    pass
        if dirty:
            a.save()
            changed += 1
    print(f'\nWrote {changed} file(s). Old tags saved to:\n  {backup}')
    print('Undo with:  python3 jptag.py --restore "' + backup + '"')


def restore(backup):
    data = json.load(open(backup))
    for path, tags in data.items():
        a = mutagen.File(path, easy=True)
        if a is None:
            print('  ! skipped', path)
            continue
        for k, v in tags.items():
            try:
                if v:
                    a[k] = v
                elif k in a:
                    del a[k]
            except Exception:
                pass
        a.save()
    print(f'Restored {len(data)} file(s).')


# ---------------------------------------------------------------- main
def main():
    if len(sys.argv) == 3 and sys.argv[1] == '--restore':
        return restore(sys.argv[2])
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        sys.exit(__doc__)
    folder = os.path.abspath(sys.argv[1])
    tracks = load_album(folder)
    if not tracks:
        sys.exit('No audio files found in that folder.')

    t0 = tracks[0]
    album = t0['album'] or os.path.basename(folder)
    artist = (t0['albumartist'] or t0['artist'] or [''])[0]
    kinds = ', '.join(sorted({os.path.splitext(t['name'])[1].lstrip('.').upper() for t in tracks}))
    print(f"\nAlbum:        {album}")
    print(f"Album artist: {'; '.join(t0['albumartist']) or '(none)'}")
    print(f"Artist:       {'; '.join(t0['artist']) or '(none)'}")
    print(f"Files:        {len(tracks)} ({kinds})\n")
    for i, t in enumerate(tracks, 1):
        extra = '' if t['artist'] == t0['artist'] else f"   [{'; '.join(t['artist'])}]"
        print(f"  {i:02d}. {t['title']}{extra}")

    plan, artists, album_new = {}, None, None
    if yes('\nLook up Japanese titles on MusicBrainz?'):
        found = from_musicbrainz(tracks, album, artist, folder)
        if found:
            plan, artists, album_new = found
    if not any(plan.values()):
        if yes('\nNo lookup result. Type the Japanese track titles yourself?'):
            plan = manual(tracks)
    elif len([v for v in plan.values() if v]) < len(tracks) and yes('\nSome tracks have no match. Type those yourself?'):
        plan = manual(tracks, plan)
    if artists is None:
        artists = manual_artist(tracks)
    if album_new is None:
        album_new = manual_album(tracks, folder)

    while True:
        preview(tracks, plan, artists, album_new)
        c = ask('\n[y] write   [e] edit a track   [a] edit artist   [l] edit album   [n] cancel: ').lower()
        if c == 'y':
            return write(tracks, plan, artists, album_new, folder)
        if c == 'l':
            album_new = manual_album(tracks, folder)
        if c == 'n':
            sys.exit('Nothing changed.')
        if c == 'a':
            artists = manual_artist(tracks)
        if c == 'e':
            n = ask('Track number: ')
            if n.isdigit() and 1 <= int(n) <= len(tracks):
                t = tracks[int(n) - 1]
                jp = ask('  Japanese: ')
                en = ask(f"  English (enter = '{english_part(t)}'): ", english_part(t))
                plan[t['path']] = combine(jp, en) if jp else (en or None)


if __name__ == '__main__':
    main()
