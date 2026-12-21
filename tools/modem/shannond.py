#!/usr/bin/env python3
# Minimal Samsung Shannon modem daemon for the mainline samsung-shannon driver.
#
# Boots the CP from the RADIO partition (RADIO=/dev/sdXN) through
# /dev/umts_boot0, the way Samsung's cbd does, and keeps it open.
# Owns /dev/umts_ipc0 (Samsung IPC), /dev/umts_rfs0 (RFS: the CP's file
# access to the AP) and /dev/umts_router (3GPP AT commands), logs the IPC
# traffic, answers the CP's NV read/write requests against a working copy of
# nv_data.bin, configures rmnetN when the CP reports the IP of a data call,
# and takes commands on a UNIX socket (see tools/modem/shc):
#
#   at <command>            AT command, returns the response
#   ipc <hex>               raw IPC message "group index type data..."
#   radio                   the radio's state: "on", "low" or "unknown"
#   radio on|off            IPC_PWR_PHONE_STATE normal / low power. Replies once the
#                           CP has done it: "ok" or "error ..."
#   signal                  signal quality in percent, "none" if not known
#   ussd new|reply <text>   send a USSD code, or an answer in an open session.
#                           Replies with the network's answer: "<m> <text in hex
#                           UTF-8>", m as in 3GPP TS 27.007 +CUSD (1: it expects a
#                           reply), or "error ..."
#   ussd cancel             end the USSD session
#   mobiledata on|off       GPRS mobile data setting
#   pdp define <cid> <apn> [<user> <password> [pap|chap]]
#                           GPRS define PDP context (IPv4); the login is used by
#                           "pdp up". Percent-encoded, for spaces
#   pdp lte <cid> <apn> [<user> <password> [pap|chap]]
#                           LTE initial attach profile. Without this command
#                           shannond finds one for the SIM by itself, see AUTO_APN
#   pdp auto <cid> <n>      as "pdp define", with the SIM's n-th settings (from 0),
#                           see AUTO_APN: "apn <name>", or "none" after the last
#   pdp up|down <cid>       activate / deactivate the PDP context
#   dial <number>           voice call (ATD<number>;)
#   answer                  answer the ringing call (ATA)
#   hangup                  end the voice calls (AT+CHUP)
#   status                  SIM / phone state / data calls / voice calls
#   sms list                received texts: one "<id> <PDU in hex>" line each
#   sms delete <id>...      delete received texts
#   sms send <PDU in hex>   send a text (SMSC address, or 00 for the SIM's, and
#                           SMS-SUBMIT TPDU). Replies once the network has
#                           answered: "ok <message reference>" or "error ..."
#   sms watch               keep the connection: a line "sms" now and after
#                           every new text (no ".", unlike the replies)
#
# Voice calls are followed through the CP's IPC call status (group 0x02,
# index 0x05) and logged as "voice ..." lines; incoming calls also through
# IPC 0x0202 and the RING / +CLIP lines on the AT channel. There is no call
# audio yet (that needs the CP <-> ABOX voice path).
#
# The message layouts are those of Samsung's libsec-ril (IpcProtocol41*).
# Received texts come as IPC 0x0402 and not through the SIM's storage, so AT
# doesn't list them. Each one is saved in SMS_DIR and only then confirmed to
# the network (IPC 0x0406): without that the network sends the same text
# again and again and holds back all later ones. Sending also goes over IPC
# (0x0401): the CP doesn't answer +CMGS, and its AT channel hangs after it.
#
# This is a test tool, not a RIL: no PIN entry or roaming logic.
import ctypes, fcntl, os, select, socket, struct, subprocess, sys, time
import xml.etree.ElementTree
from urllib.parse import unquote

NV = os.environ.get('NV', '/root/modem/efs/nv_data.bin')
RADIO = os.environ.get('RADIO')
SOCK = os.environ.get('SOCK', '/run/shannon.sock')
SMS_DIR = os.environ.get('SMS_DIR', os.path.join(os.path.dirname(os.path.abspath(NV)), 'sms'))
# AUTO_APN=0: leave the LTE attach profile to the "pdp lte" command. APN_FILE
# ("<apn> [<user> <password> [pap|chap]]") goes before the provider database
AUTO_APN = os.environ.get('AUTO_APN', '1') != '0'
APN_DB = os.environ.get('APN_DB', '/usr/share/mobile-broadband-provider-info/serviceproviders.xml')
APN_FILE = os.environ.get('APN_FILE', os.path.join(os.path.dirname(os.path.abspath(NV)), 'apn'))
APN_RETRY = float(os.environ.get('APN_RETRY', '30'))
LOG = open(os.environ.get('LOG', '/root/modem/shannond.log'), 'a', buffering=1)
AT_TIMEOUT = float(os.environ.get('AT_TIMEOUT', '30'))
# call audio: CP voice path (1 handset, 2 speaker?) and volume, and the
# script that routes the A-Box (empty: none)
CALL_PATH = int(os.environ.get('CALL_PATH', '1'))
CALL_VOLUME = int(os.environ.get('CALL_VOLUME', '5'))
CALL_AUDIO = os.environ.get('CALL_AUDIO', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'call-audio.sh'))
# the display's DPMS state, to tell the CP when the screen is off (empty: don't)
SCREEN = os.environ.get('SCREEN', '/sys/class/drm/card0-DSI-1/dpms')
t0 = time.time()
state = {'sim': None, 'phone': None, 'calls': {}, 'voice': {}, 'voice_dir': {}, 'clip': None}
# IPC call status values (libsamsung-ipc names; 1, 3 and 4 seen so far)
CALL_STATES = {1: 'dialing', 2: 'alerting', 3: 'connected', 4: 'released'}


def log(*a):
    LOG.write('%9.3f ' % (time.time() - t0) + ' '.join(str(x) for x in a) + '\n')


# ------------------------------------------------------------ CP boot
# ioctls of the vendor modem_v1 driver, _IO('o', nr)
IOCTL_MODEM_ON = 0x6f19
IOCTL_MODEM_BOOT_ON = 0x6f22
IOCTL_MODEM_BOOT_OFF = 0x6f23
IOCTL_MODEM_DL_START = 0x6f28
IOCTL_MODEM_XMIT_BOOT = 0x6f40
IOCTL_MODEM_CLR_CP_BOOTLOG = 0x6f48
IOCTL_SECURITY_REQ = 0x6f53
CP_BASE = 0x40000000            # the CP's address of the modem memory
NV_SIZE = 0x100000


def read_toc(dev):
    # 32-byte entries: name[12], file offset, CP load address, size, crc, id
    with open(dev, 'rb') as f:
        d = f.read(512)
    toc = {}
    for i in range(0, 512, 32):
        name = d[i:i + 12].split(b'\0')[0].decode()
        if not name:
            break
        toc[name] = struct.unpack('<5I', d[i + 12:i + 32])[:3]
    return toc


def xmit(boot, data, cp_addr):
    buf = ctypes.create_string_buffer(data, len(data))
    # struct modem_firmware: binary, size, m_offset, b_offset, mode, len
    arg = struct.pack('<QIIIII', ctypes.addressof(buf), len(data),
                      cp_addr - CP_BASE, 0, 0, len(data))
    fcntl.ioctl(boot, IOCTL_MODEM_XMIT_BOOT, arg)


def security_req(boot, mode, size_boot=0, size_main=0):
    fcntl.ioctl(boot, IOCTL_SECURITY_REQ,
                    struct.pack('<IIII', mode, size_boot, size_main, 0))
    log('security request mode %d' % mode)


def handshake(boot, req, resp):
    os.write(boot, struct.pack('<I', req))
    r = struct.unpack('<I', os.read(boot, 4))[0]
    if r != resp:
        raise RuntimeError('boot handshake %#x: got %#x, expected %#x' % (req, r, resp))


def boot_cp():
    toc = read_toc(RADIO)
    log('RADIO', RADIO, ' '.join('%s@%#x' % (n, t[1]) for n, t in toc.items()))
    boot = os.open('/dev/umts_boot0', os.O_RDWR)
    security_req(boot, 2)
    with open(RADIO, 'rb') as f:
        for name in ('BOOT', 'MAIN', 'VSS'):
            off, addr, size = toc[name]
            f.seek(off)
            xmit(boot, f.read(size), addr)
    with open(NV, 'rb') as f:
        xmit(boot, f.read(NV_SIZE), toc['NV'][1])
    # the secure world checks BOOT and MAIN and opens the memory to the CP
    security_req(boot, 0, toc['BOOT'][2], toc['MAIN'][2])
    fcntl.ioctl(boot, IOCTL_MODEM_ON)
    fcntl.ioctl(boot, IOCTL_MODEM_BOOT_ON)
    fcntl.ioctl(boot, IOCTL_MODEM_DL_START)
    handshake(boot, 0x900d, 0xa00d)
    handshake(boot, 0x9f00, 0xaf00)
    fcntl.ioctl(boot, IOCTL_MODEM_BOOT_OFF)     # waits for PHONE_START
    fcntl.ioctl(boot, IOCTL_MODEM_CLR_CP_BOOTLOG)
    log('CP booted')
    return boot


ipc = os.open('/dev/umts_ipc0', os.O_RDWR)
rfs = os.open('/dev/umts_rfs0', os.O_RDWR)
rt = os.open('/dev/umts_router', os.O_RDWR)
mseq = 0


def ipc_send(body):
    global mseq
    mseq = (mseq + 1) & 0xff or 1
    pkt = struct.pack('<HBB', 4 + len(body), mseq, 0) + body
    os.write(ipc, pkt)
    if body[:2] in (b'\x04\x01', b'\x0c\x08', b'\x0d\x04', b'\x0d\x14'):   # texts and logins stay out of the log
        log('ipc <-', pkt[:7].hex(' '), '... %d bytes' % len(pkt))
    else:
        log('ipc <-', pkt[:40].hex(' '))
    return mseq


# ------------------------------------------------------------ IPC builders
def msg_phone_state(on):
    return bytes([0x01, 0x07, 0x01]) + struct.pack('<H', 0x0202 if on else 0x0001)


def msg_screen(on):
    # an event: with the screen off the CP reports less
    return bytes([0x0a, 0x0f, 0x05, int(on)])


def msg_ussd(status, text=''):
    # status 1 new, 2 reply, 3 cancel; DCS 0x0f (GSM 7 bit), length, packed text
    data = gsm7_pack(text)
    if len(data) > 182:
        raise ValueError('text too long')
    head = bytes([status, 0x0f, len(data)]) if status != 3 else bytes([3, 0, 0])
    return bytes([0x0c, 0x08, 0x01]) + (head + data).ljust(185, b'\0')


def msg_sms_report(tpid):
    # SMS_DELIVER_REPORT as rild sends it: type 2, error 0 (le16), the
    # transaction id of the incoming message, 0
    return bytes([0x04, 0x06, 0x01, 2, 0, 0, tpid, 0])


def msg_mobile_data(on):
    return bytes([0x0d, 0x1d, 0x03, int(on), int(on)])


def msg_define_pdp(cid, apn):
    return bytes([0x0d, 0x01, 0x03, 1, cid, 2]) + apn.encode().ljust(101, b'\0') + bytes(23)


# The RIL has two layouts for a login: 100 bytes each for user and password if
# the CP knows CFG 0f:3a ("ext_len"), else 32 (the S8's doesn't). Without a
# login the long one works on either.
ext_len = None      # not asked yet


def login_fields(login):
    user, password, auth = login
    n = 100 if ext_len or not user else 32
    u, p = user.encode(), password.encode()
    if len(u) > n or len(p) > n:
        raise ValueError('user or password too long')
    return u.ljust(n, b'\0'), p.ljust(n, b'\0'), auth


def msg_lte_attach(cid, apn, login=('', '', 0)):
    user, password, auth = login_fields(login)
    return (bytes([0x0d, 0x14, 0x03, 1, cid, 2]) + apn.encode().ljust(101, b'\0') +
            bytes(23) + user + password + bytes([auth, 2, 0]))


def msg_pdp_state(cid, up, login=('', '', 0)):
    if not up or not login[0]:
        return bytes([0x0d, 0x04, 0x03, int(up), cid]) + bytes(244 - 5)
    user, password, auth = login_fields(login)
    # flags (le32): 1 user, 2 password, 0x10 authentication
    return (bytes([0x0d, 0x04, 0x03, 1, cid]) + struct.pack('<I', 0x13) + user + password +
            bytes(32) + bytes([auth, 0, 0]))


def login_args(w):
    # [<user> <password> [pap|chap]], percent-encoded
    if not w:
        return '', '', 0
    if len(w) < 2 or len(w) > 3 or w[2:] not in ([], ['pap'], ['chap']):
        raise ValueError('expected <user> <password> [pap|chap]')
    return unquote(w[0]), unquote(w[1]), 2 if w[2:] == ['chap'] else 1


def apn_arg(x):
    apn = unquote(x)
    if not 0 < len(apn.encode()) <= 100:
        raise ValueError('bad APN')
    return apn


logins = {}         # cid -> login of "pdp define", for "pdp up"


def msgs_call_sound():
    # the CP checks its voice device settings when a call starts: without
    # these the voice firmware fails ("VSS checkDevParam") and faults
    return [bytes([0x09, 0x09, 0x01, 0x01]),                  # clock on
            bytes([0x09, 0x03, 0x03, CALL_PATH, 0x00]),       # audio path
            bytes([0x09, 0x01, 0x03, 0x01, CALL_VOLUME])]     # voice volume


call_audio_on = False


def call_audio(on):
    global call_audio_on
    if on == call_audio_on:
        return
    call_audio_on = on
    log('call audio', 'on' if on else 'off')
    if on:
        for m in msgs_call_sound():
            ipc_send(m)
    if CALL_AUDIO and os.path.exists(CALL_AUDIO):
        subprocess.Popen(['sh', CALL_AUDIO, 'on' if on else 'off'],
                         stdin=subprocess.DEVNULL, stdout=LOG, stderr=LOG)


# ------------------------------------------------------------ LTE attach profile
# LTE never attaches without one, and the network may refuse a wrong APN. Find
# the settings for the SIM: APN_FILE, the provider database, then "internet".
# Resellers share their network's code, so the brand comes from the SIM's
# service provider name; without a match, the network's own settings go first.
# The attach tries one after the other while the phone isn't registered, and
# data ("pdp auto") starts from the one in use.
auto_apn = AUTO_APN
auto_step = None    # 'ext_len', 'imsi', 'spn' or 'sent'
auto_deadline = 0
auto_apns = []      # [(apn, login)], best first
auto_pos = 0        # the one in use
auto_imsi = ''
auto_good = False   # LTE or data has worked with it
auto_cids = {}      # cid -> (first, current position) of "pdp auto"
pdp_failed = {}     # cid -> cause
reg_status = {}     # domain -> registration status


USIM_AID = bytes.fromhex('a0000000871002f230ff018907020000')


def msg_sim_read(fid, n):
    # READ BINARY of a file of the USIM application, as rild sends it
    return (bytes([0x05, 0x05, 0x02, 0xb0, 0, 16]) + USIM_AID +
            struct.pack('<HBHH', fid, 2, 0x3f00, 0x7fff) + bytes(6) + bytes([0, 0, 0, 0, n]))


def sim_name(d):
    # EF_SPN: display condition, then 16 characters padded with ff (3GPP TS
    # 31.102 4.2.12): GSM alphabet (letters and digits as ASCII), or 80 + UCS-2
    # after the status (90 00) and the length (u8)
    if len(d) < 4 or d[0] != 0x90:
        return ''
    b = d[4:3 + d[2]]
    if b[:1] == b'\x80':
        b = b[1:]
        return b''.join(b[i:i + 2] for i in range(0, len(b) - 1, 2)
                        if b[i:i + 2] != b'\xff\xff').decode('utf-16-be', 'replace').strip()
    return ''.join(chr(c) if 32 <= c < 127 else ' ' for c in b.split(b'\xff')[0]).strip()


def name_match(sim, provider):
    # 3 the same, 2 one has a word more ("Vodafone UK"), 1 the same start
    a, b = (''.join(c.lower() if c.isalnum() else ' ' for c in x).split() for x in (sim, provider))
    ja, jb = ''.join(a), ''.join(b)
    if not a or not b:
        return 0
    if ja == jb:
        return 3
    if set(a) <= set(b) or set(b) <= set(a):
        return 2
    return int(min(len(ja), len(jb)) >= 3 and (ja.startswith(jb) or jb.startswith(ja)))


def apn_candidates(imsi, name=''):
    out = []
    try:
        with open(APN_FILE) as f:
            w = f.read().split()
        out.append((apn_arg(w[0]), login_args(w[1:])))
    except FileNotFoundError:
        pass
    except (OSError, IndexError, ValueError) as e:
        log('apn: %s: %s' % (APN_FILE, e))
    found = []
    try:
        root = xml.etree.ElementTree.parse(APN_DB).getroot()
        for code in (imsi[:5], imsi[:6]):       # two or three digits for the network
            for prov in root.iter('provider'):
                ids = [(n.get('mcc') or '') + (n.get('mnc') or '') for n in prov.iter('network-id')]
                if code not in ids:
                    continue
                apns = []
                for a in prov.iter('apn'):
                    if any(u.get('type') == 'internet' for u in a.iter('usage')):
                        user = a.findtext('username') or ''
                        chap = [x.get('method') for x in a.iter('authentication')] == ['chap']
                        apns.append((a.get('value'), (user, a.findtext('password') or '', 2 if chap else 1)
                                     if user else ('', '', 0)))
                # the network's own entry is marked primary in some countries;
                # elsewhere it is most likely the one with the most codes and APNs
                score = max([name_match(name, x.text or '') for x in prov.findall('name')], default=0)
                found.append(((-score, prov.get('primary') != 'true', -len(ids), -len(apns)), apns))
            if found:
                break
    except (OSError, xml.etree.ElementTree.ParseError) as e:
        log('apn: no provider database: %s' % e)
    found.sort(key=lambda x: x[0])
    for k, (_, apns) in enumerate(found):
        out += apns if k == 0 else apns[:1]
    out.append(('internet', ('', '', 0)))
    # an APN may be listed with several logins
    return [x for i, x in enumerate(out) if x[0] and x not in out[:i]
            and not (x == out[-1] and any(y[0] == x[0] for y in out[:i]))]


def auto_next(step, msg, timeout=5):
    global auto_step, auto_deadline
    auto_step, auto_deadline = step, time.time() + timeout
    if msg:
        ipc_send(msg)


def auto_send():
    apn, login = auto_apns[auto_pos]
    log('apn: attach profile %s%s' % (apn, ' with a login' if login[0] else ''))
    try:
        auto_next('sent', msg_lte_attach(1, apn, login), APN_RETRY)
    except ValueError as e:
        log('apn: %s: %s' % (apn, e))
        auto_next('sent', None, 0)


def auto_lookup(name):
    global auto_apns, auto_pos, auto_good
    auto_apns, auto_pos, auto_good = apn_candidates(auto_imsi, name), 0, False
    log('apn: SIM of %s "%s": %s' % (auto_imsi[:5], name, ', '.join(x[0] for x in auto_apns)))
    if auto_apn:
        ipc_send(msg_mobile_data(True))
        auto_send()
    else:
        auto_next('sent', None)


def auto_define(cid, n):
    """the SIM's n-th settings for data, counted from the ones in use"""
    if n >= len(auto_apns):
        return 'none'
    start = auto_cids[cid][0] if n and cid in auto_cids else auto_pos
    pos = (start + n) % len(auto_apns)
    auto_cids[cid] = (start, pos)
    apn, login = auto_apns[pos]
    ipc_send(msg_define_pdp(cid, apn))
    logins[cid] = login
    log('apn: data with %s%s' % (apn, ' and a login' if login[0] else ''))
    return 'apn ' + apn


def auto_input(g, i, d):
    global ext_len, auto_step, auto_apns, auto_pos, auto_good, auto_imsi
    if (g, i) == (0x0f, 0x3a) or (g, i) == (0x80, 0x01) and d[:2] == b'\x0f\x3a':
        ext_len = g == 0x0f
        if auto_step == 'ext_len':
            auto_next('imsi', bytes([0x0a, 0x02, 0x02]))
    elif (g, i) == (0x05, 0x01) and d:
        if d[0] == 0x80:            # no SIM: the next one may be another network's
            auto_step, auto_apns = None, []
            logins.clear()
            auto_cids.clear()
        elif d[0] in (0x82, 0x83) and auto_step is None:
            auto_next('ext_len', bytes([0x0f, 0x3a, 0x02]))
    elif (g, i) == (0x0a, 0x02) and d and auto_step == 'imsi':
        imsi = d[1:1 + d[0]].decode(errors='replace')
        if not imsi.isdigit() or len(imsi) < 6:
            return
        auto_imsi = imsi
        auto_next('spn', msg_sim_read(0x6f46, 17))
    elif (g, i) == (0x05, 0x05) and auto_step == 'spn':
        auto_lookup(sim_name(d))
    elif (g, i) == (0x80, 0x01) and d[:2] == b'\x05\x05' and auto_step == 'spn' and d[3:5] != b'\x00\x80':
        auto_lookup('')
    elif (g, i) == (0x08, 0x05) and len(d) >= 3:
        # access technology; domain 2 = CS, 3 = PS, 1 = both; status 2 = home,
        # 6 = roaming, 4 = denied, 7 = limited service (others: no network)
        for dom in (2, 3) if d[1] == 1 else (d[1],):
            reg_status[dom] = d[2]
        if d[0] in (0x20, 0x21) and d[2] in (2, 6):
            auto_good = True
    elif (g, i) == (0x0d, 0x09) and d and d[0] in auto_cids:
        auto_pos, auto_good = auto_cids.pop(d[0])[1], True
    elif (g, i) == (0x0d, 0x10) and len(d) >= 3 and d[1] != 1:
        # context state: cid (0 for one that didn't come up), 1 = active, cause
        for cid in [d[0]] if d[0] else list(pdp_failed):
            pdp_failed[cid] = d[2]


def auto_tick():
    global auto_pos
    if auto_step is None or time.time() < auto_deadline:
        return
    if auto_step == 'sent':
        st = reg_status.values()
        # only while a network is there and refuses: not without coverage
        if (auto_apn and not auto_good and not {2, 6} & set(st) and {4, 7} & set(st) and
                auto_pos + 1 < len(auto_apns)):
            auto_pos += 1
            auto_send()
        else:
            auto_next('sent', None, APN_RETRY)
    elif auto_step == 'ext_len':    # no answer
        auto_next('imsi', bytes([0x0a, 0x02, 0x02]))
    elif auto_step == 'spn':
        auto_lookup('')
    else:
        auto_next('imsi', bytes([0x0a, 0x02, 0x02]), APN_RETRY)


# ------------------------------------------------------------ received texts
# one file <id>.pdu per message (per part of a long one): the SMSC address
# and the SMS-DELIVER TPDU in hex, as +CMGL shows them
sms_watchers = set()
sms_recent = []     # the last PDUs, to recognise repeats of deleted texts too


def sms_ids():
    try:
        return sorted(int(f[:-4]) for f in os.listdir(SMS_DIR)
                      if f.endswith('.pdu') and f[:-4].isdigit())
    except FileNotFoundError:
        return []


def sms_path(i):
    return os.path.join(SMS_DIR, '%d.pdu' % i)


def sms_read(i):
    with open(sms_path(i)) as f:
        return f.read().strip()


def sms_sync_dir():
    fd = os.open(SMS_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sms_store(pdu):
    # on the disk before the network hears that we have it
    os.makedirs(SMS_DIR, mode=0o700, exist_ok=True)
    i = max(sms_ids(), default=0) + 1
    tmp = os.path.join(SMS_DIR, 'new')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(pdu + '\n')
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, sms_path(i))
    sms_sync_dir()
    return i


def sms_input(d):
    # type, message type, index on the SIM (le16, ffff: none), transaction
    # id, length, PDU
    if len(d) < 6 or not d[5] or len(d) < 6 + d[5]:
        log('sms: malformed message, %d bytes' % len(d))
        return
    tpid, pdu = d[4], d[6:6 + d[5]].hex()
    try:
        # the same PDU, time stamp included: the network missed our report
        if pdu in sms_recent or any(sms_read(i) == pdu for i in sms_ids()):
            log('sms: repeat')
            new = False
        else:
            log('sms: stored as %d' % sms_store(pdu))
            new = True
    except OSError as e:
        # not confirmed: the network will try again
        log('sms: cannot store: %s' % e)
        return
    ipc_send(msg_sms_report(tpid))
    if new:
        sms_recent.append(pdu)
        del sms_recent[:-32]
        for conn in list(sms_watchers):
            sms_notify(conn)


def sms_notify(conn):
    try:
        conn.send(b'sms\n', socket.MSG_DONTWAIT | socket.MSG_NOSIGNAL)
    except BlockingIOError:
        pass        # it has plenty of unread lines already
    except OSError:
        sms_watchers.discard(conn)


# ------------------------------------------------------------ radio, screen, signal
radio_wait = None       # (conn, wanted phone state, mseq, deadline)
screen = None
last_signal = None


def radio_set(conn, on):
    global radio_wait
    want = 2 if on else 1
    if radio_wait:
        return reply(conn, 'error busy')
    if state['phone'] == want:
        return reply(conn, 'ok')        # the CP refuses the state it is in (0x8005)
    # going to low power takes about 5 s: it leaves the network first
    radio_wait = (conn, want, ipc_send(msg_phone_state(on)), time.time() + 20)


def radio_done(text):
    global radio_wait
    conn, radio_wait = radio_wait[0], None
    log('radio:', text)
    reply(conn, text)


def radio_input(g, i, ty, aseq, d):
    if not radio_wait:
        return
    if (g, i) == (0x01, 0x07) and d and d[0] == radio_wait[1]:
        radio_done('ok')
    elif (g, i) == (0x80, 0x01) and len(d) >= 5 and aseq == radio_wait[2] and d[:2] == b'\x01\x07':
        code = d[3] | d[4] << 8
        if code != 0x8000:
            radio_done('error the modem refused it (%#06x)' % code)


def screen_tick():
    global screen
    if not SCREEN or not boot or state['phone'] is None:
        return
    try:
        with open(SCREEN) as f:
            on = f.read().strip() == 'On'
    except OSError:
        return
    if on != screen:
        screen = on
        ipc_send(msg_screen(on))


def signal_percent(d):
    # 0706: [1] GSM signal as in +CSQ, [4] LTE RSRP in -dBm; 99 and 0: not in use
    if len(d) < 5:
        return None
    if d[4] not in (0, 99, 255):
        return max(0, min(100, (120 - d[4]) * 100 // 40))       # -120 to -80 dBm
    if d[1] <= 31:
        return d[1] * 100 // 31
    return None


# ------------------------------------------------------------ USSD
GSM7 = ('@\u00a3$\u00a5\u00e8\u00e9\u00f9\u00ec\u00f2\u00c7\n\u00d8\u00f8\r\u00c5\u00e5'
        '\u0394_\u03a6\u0393\u039b\u03a9\u03a0\u03a8\u03a3\u0398\u039e\x1b\u00c6\u00e6\u00df\u00c9'
        ' !"#\u00a4%&\'()*+,-./0123456789:;<=>?\u00a1ABCDEFGHIJKLMNOPQRSTUVWXYZ'
        '\u00c4\u00d6\u00d1\u00dc\u00a7\u00bfabcdefghijklmnopqrstuvwxyz\u00e4\u00f6\u00f1\u00fc\u00e0')
GSM7_EXT = {0x0a: '\f', 0x14: '^', 0x28: '{', 0x29: '}', 0x2f: '\\', 0x3c: '[', 0x3d: '~',
            0x3e: ']', 0x40: '|', 0x65: '\u20ac'}
ussd_wait = None        # (conn, mseq, deadline)


def gsm7_pack(text):
    codes = []
    for c in text:
        if c not in GSM7 or c == '\x1b':
            raise ValueError('a character USSD does not have')
        codes.append(GSM7.index(c))
    if len(codes) % 8 == 7:
        codes.append(0x0d)      # else the padding reads as an @ (3GPP TS 23.038)
    n = 0
    for k, c in enumerate(codes):
        n |= c << (7 * k)
    return n.to_bytes((7 * len(codes) + 7) // 8, 'little')


def gsm7_unpack(data):
    n = int.from_bytes(data, 'little')
    codes = [n >> (7 * k) & 0x7f for k in range(len(data) * 8 // 7)]
    if len(data) % 7 == 0 and codes and codes[-1] in (0, 0x0d):
        codes.pop()             # padding
    out, esc = '', False
    for c in codes:
        if esc:
            out, esc = out + GSM7_EXT.get(c, GSM7[c]), False
        elif c == 0x1b:
            esc = True
        else:
            out += GSM7[c]
    return out


def ussd_text(dcs, data):
    if dcs == 0x11 or dcs & 0xec == 0x48 or dcs & 0xfc == 0x48:
        if dcs == 0x11:
            data = data[2:]     # the language, two packed letters
        return data.decode('utf-16-be', errors='replace')
    if dcs & 0xec == 0x44 or dcs & 0xf4 == 0xf4:
        return data.decode('latin-1')
    text = gsm7_unpack(data)
    return text[3:] if dcs == 0x10 else text    # the language and a CR


def ussd_done(text):
    global ussd_wait
    conn, ussd_wait = ussd_wait[0], None
    log('ussd:', text.split()[0], '...')
    reply(conn, text)


def ussd_input(g, i, ty, aseq, d):
    if (g, i) == (0x0c, 0x08) and ty != 2 and len(d) >= 3:
        # status (+CUSD's m plus 1), DCS, length, text
        text = ussd_text(d[1], d[3:3 + d[2]])
        if ussd_wait:
            ussd_done('%d %s' % (max(d[0] - 1, 0), text.encode().hex() or '-'))
        else:
            log('ussd: one from the network, nobody asked: dropped')
    elif ussd_wait and (g, i) == (0x80, 0x01) and len(d) >= 5 and aseq == ussd_wait[1] and d[:2] == b'\x0c\x08':
        code = d[3] | d[4] << 8
        if code != 0x8000:
            # 0x81xx: the error the network gave (3GPP TS 24.080; 36 for a code it doesn't know)
            ussd_done('error the network refused it (error %d)' % (code & 0xff) if code >> 8 == 0x81 else
                      'error the modem refused it (%#06x)' % code)


def status_tick():
    if radio_wait and time.time() > radio_wait[3]:
        radio_done('error no answer from the modem')
    if ussd_wait and time.time() > ussd_wait[2]:
        ussd_done('error no answer from the network')
    screen_tick()


# Sending, one text at a time: the verdicts carry nothing to match them by.
#   smsc     asked for the SIM's SMSC address (GET 0x040a)
#   accept   sent (EXEC 0x0401), the CP confirms with GEN_PHONE_RES 0x8001
#   verdict  the network answers in a 0x0401 notification
SMS_STEP_TIMEOUT = {'smsc': 10, 'accept': 10,
                    'verdict': float(os.environ.get('SMS_TIMEOUT', '120'))}
sms_queue = []      # [(conn, pdu)], the head is the one being sent
sms_smsc = b''
sms_step = None
sms_seq = 0
sms_deadline = 0


def sms_wait(step, seq):
    global sms_step, sms_seq, sms_deadline
    sms_step, sms_seq = step, seq
    sms_deadline = time.time() + SMS_STEP_TIMEOUT[step]


def sms_send_next():
    if not sms_queue:
        return
    pdu = sms_queue[0][1]
    if pdu[0] == 0:
        if not sms_smsc:
            return sms_wait('smsc', ipc_send(bytes([0x04, 0x0a, 0x02])))
        pdu = sms_smsc + pdu[1:]
    # SMS_SEND_MSG as rild sends it: type 2, message type 2, 0, length, PDU
    sms_wait('accept', ipc_send(bytes([0x04, 0x01, 0x01, 2, 2, 0, len(pdu)]) + pdu))


def sms_sent(text):
    global sms_step
    sms_step = None
    log('sms: send:', text)
    reply(sms_queue.pop(0)[0], text)
    sms_send_next()


def sms_send_input(g, i, ty, aseq, d):
    global sms_smsc
    if (g, i) == (0x04, 0x0a) and sms_step == 'smsc' and ty == 2:
        # length and SMSC address, padded with zeroes
        if not d or not 2 <= d[0] <= 11 or len(d) < 1 + d[0]:
            return sms_sent('error no SMSC address on the SIM')
        sms_smsc = d[:1 + d[0]]
        sms_send_next()
    elif (g, i) == (0x80, 0x01) and len(d) >= 5 and aseq == sms_seq:
        code = d[3] | d[4] << 8
        if d[:2] == b'\x04\x0a' and sms_step == 'smsc' and code != 0x8000:
            sms_sent('error no SMSC address (%#06x)' % code)
        elif d[:2] == b'\x04\x01' and sms_step == 'accept':
            if code == 0x8000:
                sms_wait('verdict', sms_seq)
            else:
                sms_sent('error the modem refused it (%#06x)' % code)
    elif (g, i) == (0x04, 0x01) and ty == 3 and len(d) >= 4 and sms_step in ('accept', 'verdict'):
        # type, result (le16: 0x80xx is the RP cause xx of 3GPP TS 24.011), message reference
        result = d[1] | d[2] << 8
        if result & 0x8000:
            sms_sent('error the network refused it (cause %d)' % (result & 0xff))
        else:
            sms_sent('ok %d' % d[3])


def sms_tick():
    if sms_step and time.time() > sms_deadline:
        sms_sent('error no answer from the %s' % ('network' if sms_step == 'verdict' else 'modem'))


def sms_delete(ids):
    for i in ids:
        try:
            os.unlink(sms_path(i))
        except FileNotFoundError:
            pass
    if ids and os.path.isdir(SMS_DIR):
        sms_sync_dir()


# ------------------------------------------------------------ IPC input
def ipc_input(b):
    global sms_smsc, last_signal
    if len(b) < 7:
        log('ipc short', b.hex(' '))
        return
    l, ms, a, g, i, ty = struct.unpack('<HBBBBB', b[:7])
    d = b[7:]
    if (g, i) == (0x04, 0x02):                # a text: its content stays out of the log
        log('ipc 0402 t%d mseq %d aseq %d: %s ...' % (ty, ms, a, d[:6].hex(' ')))
        return sms_input(d)
    if (g, i) in ((0x0a, 0x02), (0x0c, 0x08)):      # the IMSI, USSD (balances)
        log('ipc %02x%02x t%d mseq %d aseq %d: ...' % (g, i, ty, ms, a))
    else:
        log('ipc %02x%02x t%d mseq %d aseq %d: %s' % (g, i, ty, ms, a, d[:72].hex(' ')))
    auto_input(g, i, d)
    sms_send_input(g, i, ty, a, d)
    ussd_input(g, i, ty, a, d)
    if (g, i) == (0x05, 0x01) and d:          # SIM (PIN) status
        if d[0] == 0x80:                      # no SIM: the next one has its own SMSC
            sms_smsc = b''
        state['sim'] = d[0]
    elif (g, i) == (0x01, 0x07) and d:        # phone state
        state['phone'] = d[0]
    elif (g, i) == (0x07, 0x06):              # signal
        last_signal = signal_percent(d)
    elif (g, i) == (0x02, 0x05) and len(d) >= 4:    # voice call status
        # type, call id, ?, status, ?, end cause
        cid, st = d[1], CALL_STATES.get(d[3], 'state %d' % d[3])
        cause = d[5] if len(d) > 5 else 0
        log('voice call %d: %s%s' % (cid, st, ' (cause %d)' % cause if cause else ''))
        if cid == 0:
            if st != 'released':
                call_audio(True)    # before the CP has given the call an id
        elif st == 'released':
            state['voice'].pop(cid, None)
            state['voice_dir'].pop(cid, None)
        else:
            state['voice'][cid] = st
            state['voice_dir'].setdefault(cid, 'out')
            call_audio(True)
        if not state['voice'] and st == 'released':
            call_audio(False)
    elif (g, i) == (0x02, 0x02):                 # incoming call
        log('voice incoming call (IPC):', d[:32].hex(' '))
        cid = d[1] if len(d) > 1 else 0
        state['voice'][cid] = 'incoming'
        state['voice_dir'][cid] = 'in'
        call_audio(True)
    elif (g, i) == (0x0d, 0x09) and len(d) >= 15:   # GPRS IP configuration
        cid, ip = d[0], '.'.join(str(x) for x in d[3:7])
        dns = ['.'.join(str(x) for x in d[7:11]), '.'.join(str(x) for x in d[11:15])]
        state['calls'][cid] = (ip, dns)
        dev = 'rmnet%d' % (cid - 1)
        log('data call cid %d: %s dns %s -> %s' % (cid, ip, dns, dev))
        subprocess.run(['ip', 'addr', 'flush', 'dev', dev])
        subprocess.run(['ip', 'addr', 'add', ip + '/32', 'dev', dev])
        subprocess.run(['ip', 'link', 'set', dev, 'up'])
        with open('/run/shannon-%s.dns' % dev, 'w') as f:
            f.write(''.join('nameserver %s\n' % x for x in dns))
    radio_input(g, i, ty, a, d)


# ------------------------------------------------------------ RFS
rfs_buf = b''


def rfs_handle(msg):
    length, cmd, rid = struct.unpack('<IBB', msg[:6])
    data = msg[6:]
    if cmd == 0x01 and len(data) >= 8:          # NV read item
        off, ln = struct.unpack('<II', data[:8])
        with open(NV, 'rb') as f:
            f.seek(off)
            d = f.read(ln)
        body = struct.pack('<BII', 1, off, len(d)) + d
        log('rfs NV read off %#x len %#x' % (off, ln))
    elif cmd == 0x02 and len(data) >= 8:        # NV write item
        off, ln = struct.unpack('<II', data[:8])
        d = data[8:8 + ln]
        with open(NV, 'r+b') as f:
            f.seek(off)
            f.write(d)
        body = struct.pack('<BII', 1, off, len(d))
        log('rfs NV write off %#x len %#x' % (off, ln))
    elif cmd == 0x11 and len(data) >= 8:        # open file: not served yet
        flags, plen = struct.unpack('<II', data[:8])
        log('rfs open %r flags %#x -> ENOENT' % (data[8:8 + plen], flags))
        body = struct.pack('<iI', -1, 2)
    else:
        log('rfs unhandled cmd %#x id %d len %d: %s' % (cmd, rid, length, msg[:48].hex(' ')))
        return
    os.write(rfs, struct.pack('<IBB', 6 + len(body), cmd, rid) + body)


def rfs_input(b):
    global rfs_buf
    rfs_buf += b
    while len(rfs_buf) >= 6:
        length = struct.unpack('<I', rfs_buf[:4])[0]
        if length < 6 or length > 0x200000:
            log('rfs bad length', length, rfs_buf[:16].hex(' '))
            rfs_buf = b''
            return
        if len(rfs_buf) < length:
            return
        msg, rfs_buf = rfs_buf[:length], rfs_buf[length:]
        rfs_handle(msg)


# ------------------------------------------------------------ AT
at_buf = b''
at_queue = []      # [(conn, command)], the head is the one sent
at_deadline = 0


def at_send_next():
    global at_buf, at_deadline
    at_buf = b''
    if at_queue:
        at_deadline = time.time() + AT_TIMEOUT
        os.write(rt, at_queue[0][1].encode() + b'\r')
        log('at <-', at_queue[0][1])


def at_done(text):
    conn, _ = at_queue.pop(0)
    reply(conn, text)
    at_send_next()


def at_input(b):
    global at_buf
    at_buf += b
    if at_queue:
        if b'\r\nOK\r\n' in at_buf or b'ERROR' in at_buf:
            at_done(at_buf.decode(errors='replace'))
    else:
        for line in at_buf.split(b'\r\n'):
            if line.strip():
                t = line.decode(errors='replace').strip()
                log('at unsolicited:', t)
                if t == 'RING' or t.startswith('+CRING'):
                    log('voice ringing, from %s' % state['clip'])
                elif t.startswith('+CLIP:'):
                    state['clip'] = t.split('"')[1] if '"' in t else t[6:].strip()
        at_buf = b''


def reply(conn, text):
    try:
        conn.sendall(text.encode() + b'\n.\n')
    except OSError:
        pass


def command(conn, line):
    global auto_apn, ussd_wait
    w = line.split()
    if not w:
        return reply(conn, '')
    at = None
    if w[0] == 'at':
        at = line[3:]
    elif w[0] == 'dial':
        if len(w) != 2 or not all(c in '0123456789+*#' for c in w[1]):
            return reply(conn, 'usage: dial <number>')
        at = 'ATD%s;' % w[1]
    elif w[0] == 'answer':
        at = 'ATA'
    elif w[0] == 'hangup':
        at = 'AT+CHUP'
    if at is not None:
        at_queue.append((conn, at))
        if len(at_queue) == 1:
            at_send_next()
        return
    try:
        if w[0] == 'ipc':
            s = ipc_send(bytes.fromhex(line[4:]))
        elif w == ['radio']:
            return reply(conn, {1: 'low', 2: 'on'}.get(state['phone'], 'unknown'))
        elif w in (['radio', 'on'], ['radio', 'off']):
            return radio_set(conn, w[1] == 'on')
        elif w == ['signal']:
            return reply(conn, 'none' if last_signal is None else str(last_signal))
        elif w == ['ussd', 'cancel']:
            s = ipc_send(msg_ussd(3))
            if ussd_wait:
                ussd_done('error cancelled')
        elif w[0] == 'ussd' and w[1] in ('new', 'reply'):
            if ussd_wait:
                return reply(conn, 'error busy')
            text = line.split(None, 2)[2]
            ussd_wait = (conn, ipc_send(msg_ussd(1 if w[1] == 'new' else 2, text)), time.time() + 60)
            return
        elif w[0] == 'mobiledata':
            s = ipc_send(msg_mobile_data(w[1] == 'on'))
        elif w[:2] == ['pdp', 'define']:
            login = login_args(w[4:])
            s = ipc_send(msg_define_pdp(int(w[2]), apn_arg(w[3])))
            logins[int(w[2])] = login
            auto_cids.pop(int(w[2]), None)
        elif w[:2] == ['pdp', 'lte']:
            s = ipc_send(msg_lte_attach(int(w[2]), apn_arg(w[3]), login_args(w[4:])))
            auto_apn = False
        elif w[:2] == ['pdp', 'auto']:
            return reply(conn, auto_define(int(w[2]), int(w[3])))
        elif w[:2] == ['pdp', 'info']:
            c = state['calls'].get(int(w[2]))
            cause = pdp_failed.get(int(w[2]))
            return reply(conn, 'ip %s dns %s' % (c[0], ' '.join(c[1])) if c else
                         'none' if cause is None else 'failed %d' % cause)
        elif w[0] == 'pdp' and w[1] in ('up', 'down'):
            cid = int(w[2])
            pdp_failed.pop(cid, None)
            if w[1] == 'up':
                pdp_failed[cid] = None      # waiting
            s = ipc_send(msg_pdp_state(cid, w[1] == 'up', logins.get(cid, ('', '', 0))))
            if w[1] == 'down' and state['calls'].pop(cid, None):
                subprocess.run(['ip', 'addr', 'flush', 'dev', 'rmnet%d' % (cid - 1)])
        elif w[0] == 'calls':
            # the voice calls for ModemManager: "<id> <in|out> <state>"
            return reply(conn, '\n'.join('%d %s %s' % (c, state['voice_dir'].get(c, 'out'), st)
                                         for c, st in sorted(state['voice'].items())))
        elif w == ['sms', 'list']:
            return reply(conn, '\n'.join('%d %s' % (i, sms_read(i)) for i in sms_ids()))
        elif w[:2] == ['sms', 'delete']:
            sms_delete([int(x) for x in w[2:]])
            return reply(conn, 'ok')
        elif w[:2] == ['sms', 'send']:
            pdu = bytes.fromhex(w[2])
            if not 10 <= len(pdu) <= 176 or len(pdu) < 10 + pdu[0]:
                raise ValueError('not a PDU')
            sms_queue.append((conn, pdu))
            if len(sms_queue) == 1:
                sms_send_next()
            return
        elif w == ['sms', 'watch']:
            sms_watchers.add(conn)
            return sms_notify(conn)
        elif w[0] == 'status':
            return reply(conn, 'sim %s phone %s calls %s voice %s' % (
                None if state['sim'] is None else hex(state['sim']),
                state['phone'], state['calls'], state['voice']))
        else:
            return reply(conn, 'unknown command')
    except (IndexError, ValueError) as e:
        return reply(conn, 'bad arguments: %s' % e)
    except OSError as e:
        return reply(conn, 'failed: %s' % e)
    reply(conn, 'sent mseq %d' % s)


def cp_hung_up(fd):
    """True when the driver reports a hangup on this channel (the CP crashed)."""
    p = select.poll()
    p.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
    return any(ev & (select.POLLHUP | select.POLLERR) for _, ev in p.poll(0))


# ------------------------------------------------------------ main loop
try:
    os.unlink(SOCK)
except FileNotFoundError:
    pass
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(SOCK)
srv.listen(4)
clients = {}
log('started')
# kept open: closing it doesn't stop the CP, but the vendor daemon watches it
boot = boot_cp() if RADIO else None

while True:
    r, _, _ = select.select([ipc, rfs, rt, srv] + list(clients), [], [], 1)
    if at_queue and time.time() > at_deadline:
        at_done(at_buf.decode(errors='replace') + '\n(timeout)')
    sms_tick()
    status_tick()
    auto_tick()
    for f in r:
        if f == srv:
            c, _ = srv.accept()
            clients[c] = b''
        elif f in clients:
            try:
                d = f.recv(4096)
            except OSError:     # it went away with lines unread
                d = b''
            if not d:
                del clients[f]
                sms_watchers.discard(f)
                # drop its queued AT commands (not the one already sent)
                at_queue[1:] = [q for q in at_queue[1:] if q[0] != f]
                sms_queue[1:] = [q for q in sms_queue[1:] if q[0] != f]
                f.close()
                continue
            clients[f] += d
            while b'\n' in clients[f]:
                line, clients[f] = clients[f].split(b'\n', 1)
                command(f, line.decode().strip())
        else:
            b = os.read(f, 65536)
            if not b:
                if f in (ipc, rfs) and cp_hung_up(f):
                    # The driver hangs the channels up when the CP crashes
                    # (CRASH_EXIT, CRASH_RESET, its watchdog). Nothing here can
                    # bring it back: exit, and systemd restarts the service,
                    # which reloads the driver and boots the CP again.
                    log('CP went away (channel hung up): exiting for a restart')
                    sys.exit(1)
                continue
            if f == ipc:
                ipc_input(b)
            elif f == rfs:
                rfs_input(b)
            else:
                at_input(b)
