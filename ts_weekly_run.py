#!/usr/bin/env python3
"""
OneTable Trust and Safety Weekly Run Script
Produces ts_ui_data JSON directly from CSV + Salesforce queries.
No manual transcription -- every JSON field is derived from structured data.

Usage:
  python3 ts_weekly_run.py <combined_csv_path> [--no-sf]
  
  Combined CSV contains both Contact and Lead guest rows in one file.
  Contact rows have Contact IDs starting with 003.
  Lead rows (plus-ones) have Contact IDs starting with 00Q -- they are never profiled and excluded from PID calculations.
  Platform Profile ID of 0 or blank = no profile (plus-one or unprofiled guest).
  
  Legacy two-file mode still supported:
  python3 ts_weekly_run.py <contact_csv_path> <lead_csv_path> [--no-sf]

Output:
  Prints a single ```ts_ui_data ... ``` block to stdout.
  Also writes ts_ui_data_<date>.json to /home/claude/
"""

import csv, collections, json, os, sys, re
from datetime import datetime, date

# ── config ────────────────────────────────────────────────────────────────────
REVIEW_DATE = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)  # Set dynamically at runtime
# Dinner week this run covers: the Friday on or after the run date (Wed run -> +2 days, Thu run -> +1).
# Used for week_of in the JSON, Slack ping and accumulator so Wednesday and Thursday runs share one week key.
from datetime import timedelta
DINNER_FRIDAY = REVIEW_DATE + timedelta(days=(4 - REVIEW_DATE.weekday()) % 7)
# Known NuRoots devices (standing rule: automatic Suspension, overrides the first-instance rule).
# Matched by prefix so a full ID or the documented 8-character prefix both work.
KNOWN_NUROOTS_DEVICES = {
    'e08515b2': 'primary host creation device (Cases 00003748-00003769, 00004227-00004232)',
    'bac21e01d395e0c7d6854b82f068e257': 'guest account device (also Mary Fox, Case 00003760)',
}
def nuroots_match(fp):
    fp = (fp or '').strip().lower()
    if len(fp) < 8 or fp in ('nan', 'none'):
        return None
    for known in KNOWN_NUROOTS_DEVICES:
        k = known.lower()
        if fp.startswith(k) or k.startswith(fp):
            return known
    return None
SUSPICIOUS_DOMAINS = {
    'atomicmail.io','mailshield.org','tutamail.com','otheremail.org',
    'bumpmail.io','simplelogin.com','membermail.net','freemail.is','ourisp.net',
    'altaddress.org','dropons.com','jourrapide.com','armyspy.com','teleworm.us','dayrep.com',
    # Added 2026-10-01 from Alfie Elliott case
    'hudzer.com','flakeian.com','cwsgear.com','mail2usa.com',
    # Added 2026-10-14: non-bounced guest accounts made on the NuRoots guest device (Coleman/Schneider/Kimber)
    'psmscientific.com','mailserv.info','dailynutria.com','p-ttc.top','vipaccfb.cc','d4ngerssquy.info',
    # Added 2026-10-18 from the 10/16 dinners with consecutive Profile IDs and throwaway-mail guests
    'astermail.org','astermail.io','aastermail.org','altaddress.com','atomicmail.com',
    # Added 2026-10-22: look-alike domains on Michael Cuntington's fabricated plus-ones (mimic Outlook)
    'outlook.net','putlook.net',
}
# Mainstream consumer and institutional email providers. Used only by sig24: when half or more of a
# dinner's guests bounce, non-bounced guests on domains outside this list (and outside .edu/.gov) are
# counted as unrecognized. Work domains will land in "unrecognized" too, which is why sig24 is gated
# on bounces and only corroborates.
RECOGNIZED_EMAIL_DOMAINS = {
    'gmail.com','googlemail.com','yahoo.com','ymail.com','rocketmail.com','outlook.com','hotmail.com',
    'live.com','msn.com','icloud.com','me.com','mac.com','aol.com','comcast.net','verizon.net','att.net',
    'sbcglobal.net','bellsouth.net','cox.net','charter.net','optonline.net','earthlink.net','duck.com',
    'yahoo.co.uk','hotmail.co.uk','outlook.co.uk','btinternet.com','yahoo.ca','hotmail.ca','rogers.com',
    'gmx.com','gmx.de','web.de','yandex.com','yandex.ru','mail.ru','walla.co.il','walla.com','fastmail.com',
    'protonmail.com','proton.me','pm.me','tutanota.com','tuta.io',  # privacy domains are scored by sig16, not here
}
SUSPICIOUS_TLDS = {'top','cc','info','xyz','icu','site','online','shop','buzz','click','fun','rest','cyou','sbs','pw','lol'}
SEQ_MIN_PROFILED_GUESTS = 3      # Sequential guest Profile IDs needs 3 or more profiled guests (decided 2026-11-19, Pammie; was 2)
CREATION_DEVICE_MIN_HOSTS = 3     # lookup-only sweep (2026-11-19, Pammie): hosts on one dinner-creation device in the report (2 if one is flagged)
CREATION_DEVICE_SHARED_AT = 10    # hosts on one dinner-creation device in the report: shared infrastructure, not looked at
HIGH_VOLUME_THRESHOLD = 8    # FP on 8+ dinners = shared infrastructure, not scored
DEVICE_ACCOUNTS_SHARED = 20   # a device used by 20+ different accounts in the last year is shared infrastructure too (2026-11-05); counts come from Salesforce
DEVICE_ACCOUNTS = {}          # {device id: distinct accounts in the last year}, loaded with --device-accounts
# High-Nourishment coaching path (Abbie and Hannah, 2026-10-19; script flag added 2026-10-22): a Warning-tier host with
# score 5+ AND $2,500+ total Nourishment received goes to the Shabbat Journey team as a coaching case, not a T&S case.
# The script only MARKS candidates; the agent verifies against Salesforce and creates the coaching case.
HIGH_NOURISHMENT_THRESHOLD = 2500
HIGH_NOURISHMENT_MIN_SCORE = 5
# PAUSED (decided 2026-12-01, Pammie; approved by Abbie, Amy, Amalia and Naomi): the team has no capacity for the coaching calls right
# now. While False, no host is marked as a coaching candidate, no coaching host goes in the Do Not Nourish file, and these hosts are a
# standard Warning (the existing Warning email, no restriction). Hosts who meet the bars are still marked 'coaching_paused_candidate'
# so staff can see who would have been on the path. Set to True to resume the path; nothing else needs to change.
COACHING_PATH_ENABLED = False
SIGNAL_WEIGHTS = {
    'sig1': 7,   # Shared device FP host+guest, top band (90%+); 75-89% weighs 6, 51-74% weighs 5 (2026-11-04). NOT standalone since 2026-10-22: scores only with a bad or fake guest signal
    'sig2': 7,   # Cross-dinner device FP match (needs pairing)
    'sig3': 5,   # Same device FP across guests, top band (90%+); 75-89% weighs 4, 51-74% weighs 3 (2026-11-04). Needs pairing
    'sig4': 5,   # Sequential RSVP timing, tight (2026-11-05): 5+ guests with RSVP times and 80%+ of them within 3 minutes. Needs pairing
    'sig5': 3,   # VPN use (needs pairing, 30%+ of guests from known VPN ranges)
    'sig6': 0,   # Geographic mismatch (watch flag only)
    'sig7': 2,   # Same IP across guests (needs pairing, 80%+)
    'sig8': 2,   # Clearly fake guest identities -- scores standalone from 2026-10-16 (guest misuse; one violation per dinner)
    'sig25': 2,  # NEW 2026-10-16: Guest or host listed as a +1 (standalone; one violation per dinner)
    'sig9': 3,   # Suspicious guest email domains: scores from 2026-10-18 at 50%+ of guests and 2+ guests; needs pairing. Weight 3 so 100% sequential PIDs (6) + throwaway domains (3) = 9 = Nourishment Pause (these services accept mail, so guests often do not bounce)
    'sig10': 4,  # Suspicious phone number patterns (needs pairing, 50%+)
    'sig11': 4,  # Host/guest email similarity (needs pairing)
    'sig12_low': 4,  # Guest email bounces 50-74% (any type, corroborating)
    'sig12': 9,  # Guest email bounces, 90%+ (any type, high-confidence): 9, reaches Nourishment Pause standalone. 75-89% weighs 8 (2026-10-29, Pammie): stays in Warning on its own
    'sig14_low': 3,  # Sequential guest PIDs 55-99% of profiled (corroborating, can score standalone)
    'sig14': 6,  # Sequential guest PIDs 100% of profiled (Warning-eligible standalone)
    'sig14_watch': 0,  # Sequential PIDs below threshold -- surfaces observed % but does not score
    'sig14_none': 0,  # No profiled guests -- PID check not possible
    'sig15': 3,  # Recycled bounced guest lists (needs pairing -- same exact email across 2+ dinners AND bounced)
    'sig16': 1,  # Privacy domain no bounce (needs pairing)
    'sig24': 2,  # NEW 2026-10-14 (lowered from 3 same day so bounces + domains alone stay at 6 and Pause needs independent evidence): half or more of guests bounced AND non-bounced guests mostly on unrecognized domains (corroborating)
    'sig17': 3,  # AI not pass (needs guest integrity signal)
    'sig18': 3,  # Description degradation (needs pairing)
    'sig19': 2,  # Privacy type mismatch (needs pairing)
    'sig20': 2,  # Multiple future dinners (needs pairing)
    'sig_pending': 2,  # Pending guests on manual approve dinner (needs pairing)
    'sig21': 6,  # Reports from users (standalone)
    'sig22': 10, # Deliberate fraud (standalone, staff judgment)
    'sig23': 8,  # Deliberate identity change (standalone, staff judgment)
    'sig_addr': 2, # Same dinner address as another host this week (corroborating)
    'sig_cdev': 3,  # Dinner-creation device shared across hosts (decided 2026-11-19, Pammie). Needs a partner: any other signal that actually scores (not Same dinner address). Corroborating, never high confidence
    'sig_chain': 3, # Host Profile ID chain: 3+ hosts with Profile IDs within 2 of each other (decided 2026-10-29, built 2026-11-06, Pammie). Needs a partner: any other signal that actually scores
}
# Signals that qualify as High confidence when triggered at threshold.
# sig1    = shared device FP host+guest (>50%)
# sig12   = bounces 75%+
# sig21   = reports from other users
# sig22   = deliberate fraud (staff judgment)
# sig23   = deliberate identity change (staff judgment)
# Note: sig14 (100% PIDs) is NOT standalone -- requires at least one pairing signal
# UPDATED 2026-10-22 (Pammie): sig1 (Shared device fingerprint, host and guest) is no longer standalone. A device or IP match shows where to
# look, not what was found (a real family and a set of fake guests look the same on the device alone). Warning means bad or fake guests.
RSVP_BURST_MIN_GUESTS, RSVP_BURST_MINUTES, RSVP_BURST_SHARE = 5, 3, 0.80   # very tight on purpose: about 1% of dinners reach it (2026-11-05)
RECYCLED_MIN_ADDRESSES = 3   # the lookup history counts a recycled bounced guest list only when 3+ different bounced addresses repeat (Pammie, 2026-11-05)
MIN_GUESTS_FOR_BOUNCE = 3  # bounce signals need a dinner with at least 3 guests (2026-10-29, Pammie): a 1 or 2 guest dinner is not scored on bounces
STANDALONE = {'sig12', 'sig21', 'sig22', 'sig23', 'sig8', 'sig25'}
RSVP_BURST_PARTNERS = {'sig12', 'sig8', 'sig25'}   # Sequential RSVP timing needs a guest signal that scores on its own: bounces 75%+, clearly fake identities, guest or host listed as a +1 (2026-11-19, Pammie). Not the 50-74% bounce band, which needs a partner itself.
# Signals that make a case High confidence. Clearly fake guest identities (sig8) and Guest or host listed as a +1
# (sig25) score on their own (2 points, guest misuse) but are NOT high-confidence evidence (fixed 2026-10-18).
HIGH_CONFIDENCE_STANDALONE = (STANDALONE - {'sig8', 'sig25'}) | {'sig14'}
# sig14 (100% sequential guest Profile IDs) counts as High confidence per the 2026 policy, but only when it actually
# scores, and it only scores when paired with another signal (decided 2026-10-18). sig14_low never does.
GUEST_INTEGRITY_SIGNALS = {'sig12', 'sig12_low', 'sig14', 'sig14_low', 'sig10', 'sig24', 'sig8', 'sig25', 'sig15'}   # sig15 added 2026-11-04 (Pammie)
# Household-type network signals (2026-10-22, Pammie): these score ONLY when at least one bad or fake guest signal also met its
# threshold. Alone they score 0 and the host drops out of the review (truly bad actors are found through other means).
HOUSEHOLD_NETWORK_SIGNALS = {'sig1', 'sig3', 'sig7'}      # host+guest device, same device across guests, same IP across guests
FAKE_GUEST_SIGNALS = GUEST_INTEGRITY_SIGNALS | {'sig9'}   # bounces, sequential Profile IDs, hidden emails, odd domains, fake identities, guest as +1, throwaway domains
SF_BASE = "https://onetable.lightning.force.com/lightning/r/Contact/{}/view"
SF_CAMPAIGN_BASE = "https://onetable.lightning.force.com/lightning/r/Campaign/{}/view"
TS_RECORD_TYPE_ID = '012PO000001F53dYAC'  # Trust and Safety record type for Salesforce Cases
FP_BASE = "https://api.onetable.org/cp/device_activity/details?fingerprint={}"
SF_OPP_BASE = "https://onetable.lightning.force.com/lightning/r/Opportunity/{}/view"

# Dinner-level opportunity links (Campaign lookups to Opportunity records). The three columns were
# added to the weekly report on 2026-10-12. They never change scores or tiers: they only make the
# review UI call out any case whose dinner is linked to a partnership, gift card, or splashy event opportunity.
OPPORTUNITY_TYPES = [
    ('partnership', 'Partnership opportunity', 'Partnership Opportunity'),
    ('gift_card', 'Gift card opportunity', 'Gift Card Opportunity'),
    ('splashy_event', 'Splashy event opportunity', 'Splashy Event Opportunity'),
]
OPP_BLANKS = {'', '-', '--', '\u2014', 'n/a', 'na', 'none', 'null', 'nan', 'false', '0'}


def _opportunity_header(header):
    """Map a report column header to a canonical opportunity column, or None.
    Tolerant of how the report labels the lookup, e.g. 'Partnership Opportunity' or
    'Partnership Opportunity: Opportunity Name'."""
    h = (header or '').lower()
    if 'opportunit' not in h:
        return None
    if 'partner' in h:
        return 'Partnership Opportunity'
    if 'gift' in h and 'card' in h:
        return 'Gift Card Opportunity'
    if 'splashy' in h:
        return 'Splashy Event Opportunity'
    return None


def get_opportunities(camp):
    """Opportunity associations for one dinner (campaign), as read from the weekly report."""
    out = []
    opps = (camp or {}).get('_opps') or {}
    for key, label, header in OPPORTUNITY_TYPES:
        v = opps.get(header)
        if not v:
            continue
        item = {'type': key, 'label': label, 'value': v, 'url': ''}
        if re.fullmatch(r'006[A-Za-z0-9]{12}(?:[A-Za-z0-9]{3})?', v):
            item['url'] = SF_OPP_BASE.format(v)
            item['value'] = 'Opportunity record'
        out.append(item)
    return out


def sf_15_to_18(id15):
    """Convert 15-char Salesforce ID to 18-char. Used only as fallback."""
    if not id15 or len(id15) != 15:
        return id15
    chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    suffix = ""
    for i in range(3):
        chunk = id15[i*5:(i+1)*5]
        val = sum(1 << j for j, c in enumerate(chunk) if c.isupper())
        suffix += chars[val]
    return id15 + suffix


# DNN Reason column (DNN_Reason__c on Contact; added to the report 2026-10-14). Values today:
# "Trust & Safety", "Graduated", or blank. Graduated hosts are not T&S cases and do not belong in the
# DNN hosts section. Header matched loosely (e.g. "DNN Reason", "Contact: DNN Reason").
DNN_REASON_SEEN = {'column': False}
def _is_dnn_reason_header(k):
    norm = re.sub(r'[^a-z]', '', (k or '').lower())
    return norm.endswith('dnnreason') or norm.endswith('donotnourishreason')


# Contact bounce data for plus-ones (2026-10-22, Pammie). A plus-one entered as a Lead often has a blank bounce field even when the same
# email address rejects on the person's Contact record (Mandrill writes the event to the Contact). A blank Lead field means no data, not a
# working inbox. {lowercased email: {'reason': ..., 'date': ...}}, filled from --contact-bounces before the report is read.
CONTACT_BOUNCES = {}


def load_contact_bounces(path):
    """Read the Contact bounce lookup file: the rows exactly as the connector returns them (Email, Mandrill_Bounce_Reason__c,
    Mandrill_Bounce_Time_Date__c), as a list, or {records: [...]}, or already keyed by email."""
    raw = json.load(open(path))
    if isinstance(raw, dict) and isinstance(raw.get('records'), list):
        raw = raw['records']
    rows = raw if isinstance(raw, list) else [dict(v, Email=k) for k, v in raw.items() if isinstance(v, dict)]
    n = 0
    for r in rows:
        if not isinstance(r, dict):
            continue
        email = (r.get('Email') or r.get('email') or '').strip().lower()
        if not email or email in CONTACT_BOUNCES:
            continue
        reason = (r.get('Mandrill_Bounce_Reason__c') or r.get('reason') or '').strip() or 'bounced (Contact record)'
        date = r.get('Mandrill_Bounce_Time_Date__c') or r.get('date') or ''
        CONTACT_BOUNCES[email] = {'reason': reason, 'date': date}
        n += 1
    print(f"[T&S] Contact bounce lookup: {n} bounced Contact email(s) loaded", file=sys.stderr)
    return n


# Lookup history (2026-11-04, Pammie): for hosts with a gated high-confidence signal, one Salesforce query returns the guest addresses that bounce
# and appear at 2 or more of the host's dinners in the last year. {host contact id (15): {'addresses': n, 'min': dinners, 'max': dinners}}.
LOOKUP_HISTORY = {}


def load_lookup_history(path):
    """Read the lookup history rows exactly as the connector returns them: Host__c (or Campaign.Host__c), Campaign_Member_Email__c, dinners."""
    raw = json.load(open(path))
    if isinstance(raw, dict) and isinstance(raw.get('records'), list):
        raw = raw['records']
    n = 0
    for r in raw if isinstance(raw, list) else []:
        if not isinstance(r, dict):
            continue
        host = str(r.get('Host__c') or r.get('Campaign.Host__c') or '')[:15]
        email = (r.get('Campaign_Member_Email__c') or '').strip().lower()
        try:
            d = int(r.get('dinners') or r.get('expr0') or 0)
        except (TypeError, ValueError):
            d = 0
        if not host or not email or d < 2:
            continue
        h = LOOKUP_HISTORY.setdefault(host, {'addresses': 0, 'min': d, 'max': d})
        h['addresses'] += 1
        h['min'], h['max'] = min(h['min'], d), max(h['max'], d)
        n += 1
    _few = [h for h, v in LOOKUP_HISTORY.items() if v['addresses'] < RECYCLED_MIN_ADDRESSES]
    for h in _few:
        del LOOKUP_HISTORY[h]
    n = sum(v['addresses'] for v in LOOKUP_HISTORY.values())
    print(f"[T&S] Lookup history: {n} recycled bounced guest address(es) for {len(LOOKUP_HISTORY)} host(s) with {RECYCLED_MIN_ADDRESSES}+ addresses; "
          f"{len(_few)} host(s) with fewer are not counted", file=sys.stderr)
    return n


def load_device_accounts(path):
    """Read the device account counts exactly as the connector returns them: Device_ID__c and accounts."""
    raw = json.load(open(path))
    if isinstance(raw, dict) and isinstance(raw.get('records'), list):
        raw = raw['records']
    n = 0
    for r in raw if isinstance(raw, list) else []:
        if isinstance(r, dict) and r.get('Device_ID__c'):
            try:
                DEVICE_ACCOUNTS[str(r['Device_ID__c']).strip()] = int(r.get('accounts') or r.get('expr0') or 0)
                n += 1
            except (TypeError, ValueError):
                pass
    shared = sum(1 for v in DEVICE_ACCOUNTS.values() if v >= DEVICE_ACCOUNTS_SHARED)
    print(f"[T&S] Device account counts: {n} device(s) read, {shared} with {DEVICE_ACCOUNTS_SHARED}+ accounts treated as shared infrastructure", file=sys.stderr)
    return n


def parse_csv(contact_path, lead_path=None):
    """Parse a single combined CSV (or Contact + Lead CSVs) into campaigns dict.
    
    Combined CSV: one report containing both Contact and Lead guest rows.
    Contact guest rows have Contact ID populated; Lead guest rows have Lead ID populated.
    Lead rows never have Platform Profile IDs -- they are always plus-ones.
    
    Legacy two-file mode still supported if lead_path is provided.
    """
    KEEP = {
        "Campaign ID","Start Date","Campaign Status","Address","Member Status",
        "Platform Profile ID","First Name","Last Name","Host?","Campaign Member Email",
        "Mandrill Bounce Reason","Mandrill Bounce Time/Date","RSVP Device Fingerprint ID",
        "RSVP IP","Contact ID","Do Not Nourish","Suspended Flag","Problem Flag",
        "Problem Flag Reason","AI Not Pass Summary","Further Review Reason",
        "Unresolved Further Review Reason","Dinner Privacy","Host Application Date OLD",
        "Host Application Date","Campaign Name","FYI Flag Reason",
        "Dinner Created Device ID","Total Eligible Nourishment","Grant Application",
        "Campaign Description","Total Nourishment Received","Requested Nourishment","Notes",
        "Email","Lead: Created Date","Mandrill Bounce Time + Date","Reservation Created",
        # New device/IP fields (populated from 2026-08-21 onward; legacy RSVP fields empty from that date)
        "Device ID","IP Address Reservation","Platform ID","Profile Created Device ID",
        "Mailing Zip/Postal Code","Area","Guest Count Met?",
        # The host's own words (2026-10-22): shown on the card as context only
        "Platform Bio","Core Value (Welcome Video)"
    }
    ONETABLE_DOMAIN = 'onetable.org'

    def read_and_classify(path):
        """Read CSV rows and classify each as host, contact guest, or lead guest."""
        rows = []
        with open(path, encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                r = {k: row.get(k, '').strip() for k in reader.fieldnames if k in KEEP}
                # Dinner-level opportunity links (columns added 2026-10-12); headers matched loosely
                for k in reader.fieldnames:
                    canon = _opportunity_header(k)
                    if canon:
                        v = (row.get(k, '') or '').strip()
                        if v.lower() not in OPP_BLANKS and not r.get(canon):
                            r[canon] = v
                for k in reader.fieldnames:
                    if _is_dnn_reason_header(k):
                        DNN_REASON_SEEN['column'] = True
                        v = (row.get(k, '') or '').strip()
                        if v and v.lower() not in ('nan', 'none', '-') and not r.get('DNN Reason'):
                            r['DNN Reason'] = v
                # Normalise email field -- Lead rows may use 'Email' instead of 'Campaign Member Email'
                if not r.get('Campaign Member Email') and r.get('Email'):
                    r['Campaign Member Email'] = r.pop('Email', '')
                # Device/IP field migration: Device_ID__c and IP_Address_Reservation__c replaced
                # RSVP_Device_Fingerprint_ID__c and RSVP_IP__c from 2026-08-21. Coalesce so every
                # downstream signal reads one field. Legacy field wins when both are populated.
                if not r.get('RSVP Device Fingerprint ID') and r.get('Device ID'):
                    r['RSVP Device Fingerprint ID'] = r['Device ID']
                if not r.get('RSVP IP') and r.get('IP Address Reservation'):
                    r['RSVP IP'] = r['IP Address Reservation']
                # Classify as Lead if Lead ID present and no Contact ID
                contact_id = r.get('Contact ID', '').strip()
                # With single-column format, Lead IDs start with 00Q, Contact IDs with 003
                r['is_lead'] = contact_id.startswith('00Q') if contact_id else False
                # Normalize: leads store ID in contact_id field, blank Lead ID column no longer needed
                # Lead guests never have Profile IDs
                if r['is_lead']:
                    r['Platform Profile ID'] = ''
                rows.append(r)
        return rows

    all_rows = read_and_classify(contact_path)

    # Legacy two-file mode
    if lead_path:
        lead_rows = read_and_classify(lead_path)
        for r in lead_rows:
            r['is_lead'] = True
            r['Platform Profile ID'] = ''
        all_rows += lead_rows

    campaigns = collections.defaultdict(lambda: {
        'host': None, 'guests': [], 'name': '', 'address': '', 'description': '',
        '_skip': False, '_existing_case': False, '_suspended_status': '', '_opps': {}
    })

    for row in all_rows:
        cid = row.get('Campaign ID', '')
        ms = row.get('Member Status', '')

        if ms == 'Host':
            # Staff exclusion
            host_email = row.get('Campaign Member Email', '').lower().strip()
            if host_email.endswith('@' + ONETABLE_DOMAIN):
                campaigns[cid]['_skip'] = True
                continue

            # Suspended host filter
            suspended = str(row.get('Suspended Flag', '')).strip() in ('1', '1.0', 'True', 'true')
            dnn = str(row.get('Do Not Nourish', '')).strip() in ('1', '1.0', 'True', 'true')
            status = row.get('Campaign Status', '').strip().lower()
            if suspended and status in ('not nourishing', 'aborted'):
                campaigns[cid]['_skip'] = True
                continue

            campaigns[cid]['host'] = row
            campaigns[cid]['name'] = row.get('Campaign Name', '')
            campaigns[cid]['address'] = row.get('Address', '')
            campaigns[cid]['description'] = row.get('Campaign Description', '')
            campaigns[cid]['privacy'] = row.get('Dinner Privacy', '')

            # Suspended with active dinner → existing cases, high priority
            if suspended and status not in ('not nourishing', 'aborted'):
                campaigns[cid]['_existing_case'] = True
                campaigns[cid]['_suspended_status'] = row.get('Campaign Status', '')
                campaigns[cid]['_existing_case_type'] = 'suspension'

            # Graduated hosts carry Do Not Nourish but are not T&S cases. Score them like any other host
            # and keep them out of the DNN hosts section. The original value is kept for context.
            dnn_reason = (row.get('DNN Reason', '') or '').strip()
            if dnn and not suspended and dnn_reason.lower() == 'graduated':
                row['_dnn_original'] = row.get('Do Not Nourish', '')
                row['Do Not Nourish'] = ''
                campaigns[cid]['_dnn_graduated'] = True
                dnn = False

            # DNN (not suspended) with active dinner → existing cases, softer flag
            elif dnn and not suspended and status not in ('not nourishing', 'aborted'):
                campaigns[cid]['_existing_case'] = True
                campaigns[cid]['_suspended_status'] = row.get('Campaign Status', '')
                campaigns[cid]['_existing_case_type'] = 'dnn'
                campaigns[cid]['_dnn_reason'] = dnn_reason

        elif ms in ('Attended', 'Applied', 'Pending', 'Guest of Guest'):
            campaigns[cid]['guests'].append(row)

        for _h in ('Partnership Opportunity', 'Gift Card Opportunity', 'Splashy Event Opportunity'):
            _v = row.get(_h, '')
            if _v and _h not in campaigns[cid]['_opps']:
                campaigns[cid]['_opps'][_h] = _v

        if not campaigns[cid]['description'] and row.get('Campaign Description', '').strip():
            campaigns[cid]['description'] = row.get('Campaign Description', '')

    # Plus-ones that are also Contacts (2026-10-22): count each person once, and never treat a blank Lead bounce field as clean.
    def _gmail(g):
        return (g.get('Email') or g.get('Campaign Member Email') or '').strip().lower()
    for _c in campaigns.values():
        _gs = _c['guests']
        _contact_emails = {_gmail(g) for g in _gs if not g.get('is_lead') and _gmail(g)}
        _kept, _removed = [], 0
        for g in _gs:
            if g.get('is_lead') and _gmail(g) in _contact_emails:
                _removed += 1      # same person as a Contact guest at this dinner: the Contact row counts
                continue
            _kept.append(g)
        _c['guests'] = _kept
        _c['_duplicate_guests_removed'] = _removed
        for g in _kept:
            if g.get('is_lead') and not (g.get('Mandrill Bounce Reason') or '').strip():
                b = CONTACT_BOUNCES.get(_gmail(g))
                if b:
                    g['Mandrill Bounce Reason'] = b['reason']
                    g['Mandrill Bounce Time/Date'] = b['date']
                    g['_bounce_from_contact'] = True

    filtered = {k: v for k, v in campaigns.items() if not v.get('_skip')}
    return dict(filtered), len(all_rows)


def _parse_report_date(v):
    """Report dates come as M/D/YYYY; Salesforce dates as YYYY-MM-DD. Returns a datetime or None."""
    v = str(v or '').strip()
    for f, n in (('%Y-%m-%d', 10), ('%m/%d/%Y', None)):
        try:
            return datetime.strptime(v[:n] if n else v, f)
        except ValueError:
            pass
    return None


def _report_app_date(host):
    """The host's application date from the report. The column is named 'Host Application Date' in some reports and
    'Host Application Date OLD' in others (2026-11-04). The report value can differ from Salesforce and is blank for some hosts:
    use it to shortlist, and confirm in Salesforce."""
    h = host or {}
    return _parse_report_date(h.get('Host Application Date') or h.get('Host Application Date OLD'))


TS_CLOSED = ('Closed - Resolved', 'Closed - Unresolved')


def _truly_open(c):
    """A Trust and Safety case is open when its Trust and Safety status is not closed. The standard Case Status stays at New on closed
    Warning cases (found 2026-11-05), so it cannot decide this."""
    return (c.get('ts_status') or '') not in TS_CLOSED


def _grant_app_date(apps):
    """The host's application date from their grant applications (Grant_Applicant__c, linked through Primary_Applicant__c) when the Contact's
    Host_Application_Date__c is blank (2026-11-04, Pammie). The created date matched Host_Application_Date__c for every host that has both.
    Uses the earliest Approved or Host application if there is one, otherwise the earliest of any. Returns a datetime or None."""
    rows = []
    for a in apps or []:
        d = _parse_report_date(str(a.get('created') or a.get('CreatedDate') or '')[:10])
        if d:
            rows.append((d, str(a.get('status') or a.get('Application_Status__c') or '')))
    if not rows:
        return None
    pool = [r for r in rows if r[1] in ('Approved', 'Host')] or rows
    return min(pool, key=lambda r: r[0])[0]


def _effective_app_date(sf_data, host):
    """YYYY-MM-DD string: the Salesforce Contact date, else the earliest grant application date, else the report date, else ''."""
    sf = sf_data or {}
    v = str(sf.get('Host_Application_Date__c') or '')[:10]
    if v:
        return v
    g = _grant_app_date(sf.get('_grant_apps'))
    if g:
        return g.strftime('%Y-%m-%d')
    r = _report_app_date(host)
    return r.strftime('%Y-%m-%d') if r else ''


def build_fp_maps(campaigns):
    """Build cross-dinner FP map using full IDs.
    Includes dinner creation device IDs (Dinner_Created_Device_ID__c) so that
    hosts who created dinners on the same device are clustered together, not just
    hosts whose guests share a device. This is the stronger signal -- a host creating
    dinners on a shared device is harder to explain innocently than guests RSVPing
    from a shared device.
    """
    all_fps = collections.defaultdict(set)
    for cid, camp in campaigns.items():
        # Include dinner creation device ID
        creation_device = camp.get('dinner_created_device_id', '') or (
            camp['host'].get('Dinner Created Device ID', '') if camp['host'] else '')
        if creation_device and creation_device not in ('nan', 'None', ''):
            all_fps[creation_device].add(cid)
        # Include profile creation device ID -- strongest signal: same device created the host accounts
        profile_device = camp['host'].get('Profile Created Device ID', '') if camp['host'] else ''
        if profile_device and profile_device not in ('nan', 'None', ''):
            all_fps[profile_device].add(cid)
        if camp['host']:
            fp = camp['host'].get('RSVP Device Fingerprint ID', '')
            if fp:
                all_fps[fp].add(cid)
        for g in camp['guests']:
            fp = g.get('RSVP Device Fingerprint ID', '')
            if fp:
                all_fps[fp].add(cid)
    high_volume = ({fp for fp, cids in all_fps.items() if len(cids) >= HIGH_VOLUME_THRESHOLD}
                   | {fp for fp, n in DEVICE_ACCOUNTS.items() if n >= DEVICE_ACCOUNTS_SHARED})
    _shared_acc = {fp for fp, n in DEVICE_ACCOUNTS.items() if n >= DEVICE_ACCOUNTS_SHARED}
    cross_dinner = {fp: list(cids) for fp, cids in all_fps.items()
                    if 3 <= len(cids) < HIGH_VOLUME_THRESHOLD and fp not in _shared_acc}
    all_cross = {fp: list(cids) for fp, cids in all_fps.items() if len(cids) >= 2 and fp not in _shared_acc}
    return high_volume, cross_dinner, all_cross, all_fps


def score_campaign(cid, camp, cross_dinner, high_volume, campaigns=None):
    """
    Score a single campaign. Returns dict of raw signals keyed by signal ID.
    Pairing is applied AFTER all raw signals are computed to avoid circular deps.
    """
    host = camp['host']
    guests = camp['guests']
    n = len(guests)
    raw = {}  # sig_key -> {weight, desc, observed, threshold, threshold_met, score_contribution}

    def add_sig(key, desc, observed, threshold, threshold_met, contribution=None):
        w = SIGNAL_WEIGHTS[key]
        raw[key] = {
            'sig_key': key,
            'name': SIG_NAMES[key],
            'weight': w,
            'desc': desc,
            'observed': observed,
            'threshold': threshold,
            'threshold_met': threshold_met,
            'score_contribution': contribution if contribution is not None else (w if threshold_met else 0),
            'triggered': threshold_met,
        }

    # ── Signal 1: Shared FP host+guest (standalone, 50%+, min 3 guests) ──────
    # UPDATED 2026-10-22: the host's devices now include the device that CREATED THE DINNER and the device that created the
    # host's PROFILE, not only the host's own RSVP device. Guests RSVPing from the device that created the dinner is the
    # clearest form of "host's device used for guests" (missed for Michael Cuntington and Shira Perry before this change).
    host_fp = host.get('RSVP Device Fingerprint ID', '') if host else ''
    guest_fps = [g.get('RSVP Device Fingerprint ID', '') for g in guests
                 if g.get('RSVP Device Fingerprint ID', '')]
    _bad = ('', 'nan', 'None')
    _creation_dev = (camp.get('dinner_created_device_id', '') or (host.get('Dinner Created Device ID', '') if host else '') or '')
    _profile_dev = host.get('Profile Created Device ID', '') if host else ''
    host_devices = {}   # fingerprint -> how it is tied to the host
    if host_fp and host_fp not in _bad:
        host_devices[host_fp] = "host's RSVP device"
    for _d, _label in ((_creation_dev, "dinner-creation device"), (_profile_dev, "profile-creation device")):
        # Devices seen on 8+ dinners are shared infrastructure, so the newly added devices skip them
        if _d and _d not in _bad and _d not in high_volume and _d not in host_devices:
            host_devices[_d] = f"host's {_label}"
    matched_devices = set()   # host devices that guests shared (used below to count the same fact once)
    sig1_met = False
    if host_devices and n >= 3:  # min 3 guests required for device FP signals
        shared = [fp for fp in guest_fps if fp in host_devices]
        pct = len(shared) / n
        met = pct > 0.50
        if met:
            matched_devices = {fp for fp in shared}
            sig1_met = True
        _which = ', '.join(sorted({host_devices[fp] for fp in shared})) or "host's devices"
        _fpshow = ', '.join(sorted(matched_devices)) if matched_devices else (host_fp or _creation_dev or _profile_dev)
        _w1 = 7 if pct >= 0.90 else (6 if pct >= 0.75 else 5)      # bands (2026-11-04, Pammie): 51-74% weighs 5, 75-89% weighs 6, 90%+ weighs 7
        add_sig('sig1',
                f"Shared device fingerprint host and guest: {len(shared)}/{n} ({round(100*pct)}%) [{_fpshow}] ({_which})",
                f"{round(100*pct)}% ({len(shared)}/{n} guests)", "More than 50% (min 3 guests; bands 51-74% 5, 75-89% 6, 90%+ 7; scores only with a bad or fake guest signal)", met,
                contribution=(_w1 if met else 0))
        raw['sig1']['weight'] = _w1

    # ── Signal 2: Cross-dinner FP match (needs pairing, any, skip high-volume) ──
    # Only score if 2+ guests in this dinner share the cross-dinner FP
    dinner_fps = set(guest_fps)
    if host_fp:
        dinner_fps.add(host_fp)
    cross_hits = []
    for fp, nd in [(fp, len(cross_dinner[fp])) for fp in dinner_fps
                   if fp in cross_dinner and fp not in high_volume]:
        # Count how many guests in THIS dinner share this FP
        guests_with_fp = guest_fps.count(fp) if hasattr(guest_fps, 'count') else sum(1 for g in guest_fps if g == fp)
        if guests_with_fp >= 3 or (guests_with_fp >= 2 and host_fp == fp):
            # Require at least one OTHER dinner to also have 50%+ concentration
            # This filters holiday/venue coincidences where a device appears briefly across many dinners
            other_cids = [c for c in cross_dinner[fp] if c != cid]
            high_conc_other = False
            for other_cid in other_cids:
                other_camp = campaigns.get(other_cid, {})
                other_guests = other_camp.get('guests', [])
                if not other_guests:
                    continue
                other_fp_count = sum(1 for g in other_guests if g.get('RSVP Device Fingerprint ID','') == fp or g.get('Device ID','') == fp)
                if len(other_guests) >= 3 and other_fp_count / len(other_guests) > 0.50:
                    high_conc_other = True
                    break
            if high_conc_other:
                cross_hits.append((fp, nd, guests_with_fp))
    if sig1_met:
        # Count the host's own device once (Pammie, 2026-10-22): when Shared device fingerprint, host and guest already
        # scored on a device, the same device is not also scored as a cross-dinner match.
        cross_hits = [h for h in cross_hits if h[0] not in matched_devices]
    if cross_hits and n >= 3:  # min 3 guests required
        total_weight = SIGNAL_WEIGHTS['sig2'] * len(cross_hits)
        descs = []
        other_cids = []
        for fp, nd, gc in cross_hits:
            other_dinner_cids = [c for c in cross_dinner[fp] if c != cid]
            other_cids.extend(other_dinner_cids)
            descs.append(f"{fp} across {nd} dinners ({gc} guests share it here; other dinners: {', '.join(other_dinner_cids)})")
        add_sig('sig2',
                "Cross-dinner device fingerprint match: " + "; ".join(descs),
                f"{len(cross_hits)} FP(s) across multiple dinners",
                "Any (needs pairing, min 3 guests, ≥2 guests sharing)", True,
                contribution=total_weight)

    # ── Signal 3: Same FP across guests (needs pairing, 25%+, min 3 guests, min 2 sharing) ──
    if n >= 3 and guest_fps:  # min 3 guests required
        fp_counts = collections.Counter(guest_fps)
        top_fp, top_count = fp_counts.most_common(1)[0]
        if top_fp not in high_volume:
            pct = top_count / n
            # Require at least 2 guests sharing the same FP -- 1 guest is not meaningful
            met = pct > 0.50 and top_count >= 3
            _note = ""
            if met and sig1_met and top_fp in matched_devices:
                # Same fact as Shared device fingerprint, host and guest: score it once (Pammie, 2026-10-22)
                met = False
                _note = " (not scored, same evidence as Shared device fingerprint, host and guest)"
            _w3 = 5 if pct >= 0.90 else (4 if pct >= 0.75 else 3)      # bands (2026-11-04, Pammie): 51-74% weighs 3, 75-89% weighs 4, 90%+ weighs 5
            add_sig('sig3',
                    f"Same device fingerprint across guests: {top_count}/{n} ({round(100*pct)}%) [{top_fp}]{_note}",
                    f"{round(100*pct)}% ({top_count}/{n} guests)", "More than 50% and 3+ guests sharing (min 3 guests total; bands 51-74% 3, 75-89% 4, 90%+ 5)", met,
                    contribution=(_w3 if met else 0))
            raw['sig3']['weight'] = _w3

    # ── Signal 12: Guest email bounces (any type -- hard or reject combined) ──
    # 50-74% = weight 4 corroborating; 75%+ = weight 9 high-confidence Nourishment Pause eligible
    # Bounces on throwaway domains always count regardless of Mandrill classification
    def is_bounce(g):
        reason = g.get('Mandrill Bounce Reason', '').lower()
        if not reason or reason == 'nan': return False
        email = g.get('Campaign Member Email', '').lower()
        domain = email.split('@')[1] if '@' in email else ''
        if 'bounce' in reason or 'reject' in reason or 'invalid' in reason: return True
        if domain in SUSPICIOUS_DOMAINS and reason.strip(): return True
        return False

    # Leads (plus-ones) have real email addresses and are included in bounce calculations.
    # Lead exclusion applies only to PID and device signals where plus-ones don't register independently.
    bounced = [g for g in guests if is_bounce(g)]
    if n > 0:
        pct = len(bounced) / n
        if n >= MIN_GUESTS_FOR_BOUNCE and pct >= 0.75:
            _w12 = 9 if pct >= 0.90 else 8            # 90%+ weighs 9, 75-89% weighs 8 (2026-10-29, Pammie)
            add_sig('sig12',
                    f"Guest email bounces ({'90%+' if pct >= 0.90 else '75-89%'}): {len(bounced)}/{n} ({round(100*pct)}%) -- any bounce type",
                    f"{round(100*pct)}% ({len(bounced)}/{n} guests)", "75%+", True, contribution=_w12)
            raw['sig12']['weight'] = _w12
        elif n >= MIN_GUESTS_FOR_BOUNCE and pct >= 0.50:   # 50% and up (decided 2026-11-04; was > 0.50 until 2026-12-16, Pammie)
            add_sig('sig12_low',
                    f"Guest email bounces (50-74%): {len(bounced)}/{n} ({round(100*pct)}%) -- any bounce type",
                    f"{round(100*pct)}% ({len(bounced)}/{n} guests)", "50-74% (needs pairing)", True)

        # ── Signal 24 (NEW 2026-10-14): unrecognized domains on the guests who did NOT bounce ──
        # When half or more of a dinner's guests bounce, the remaining guests are suspect too. If most of
        # them use domains outside mainstream providers (temp-mail style domains such as mailserv.info,
        # p-ttc.top), score a corroborating signal. Gated on bounces, so it never scores on domain alone.
        if pct >= 0.50 and n >= MIN_GUESTS_FOR_BOUNCE:
            def _dom(g):
                e = (g.get('Campaign Member Email', '') or '').strip().lower()
                return e.split('@', 1)[1] if '@' in e else ''
            bounced_ids = {id(g) for g in bounced}
            not_bounced = [g for g in guests if id(g) not in bounced_ids and _dom(g)]
            def _unrecognized(d):
                if d in RECOGNIZED_EMAIL_DOMAINS: return False
                if d.endswith('.edu') or d.endswith('.gov') or '.ac.' in d or d.endswith('.mil'): return False
                return True
            odd = [g for g in not_bounced if _unrecognized(_dom(g))]
            if not_bounced and odd:
                odd_pct = len(odd) / len(not_bounced)
                met = len(odd) >= 2 and odd_pct >= 0.50
                doms = sorted({_dom(g) for g in odd})
                odd_tld = [d for d in doms if d.rsplit('.', 1)[-1] in SUSPICIOUS_TLDS or d in SUSPICIOUS_DOMAINS]
                add_sig('sig24',
                        f"Unrecognized email domains on non-bounced guests: {len(odd)}/{len(not_bounced)} non-bounced guests "
                        f"({round(100*odd_pct)}%) after {len(bounced)}/{n} bounced. Domains: {', '.join(doms[:6])}"
                        + (f". Temp-mail style or known-bad: {', '.join(odd_tld[:6])}" if odd_tld else "")
                        + ". Verify in Salesforce (account creation time, device) before treating as fake.",
                        f"{len(odd)}/{len(not_bounced)} non-bounced guests ({round(100*odd_pct)}%)",
                        "50%+ bounced, then 50%+ of non-bounced on unrecognized domains and ≥2 guests", met)

    # ── Signal 4: Sequential RSVP timing, tight (2026-11-05, Pammie): the report carries "Reservation Created" to the minute ──
    _rt = []
    for g in guests:
        _t = (g.get('Reservation Created') or '').strip()
        for _fmt in ('%m/%d/%Y %I:%M %p', '%m/%d/%Y %H:%M'):
            try:
                _rt.append(datetime.strptime(_t, _fmt))
                break
            except ValueError:
                pass
    if len(_rt) >= RSVP_BURST_MIN_GUESTS:
        _rt.sort()
        _best = _j = 0
        for _i in range(len(_rt)):
            while (_rt[_i] - _rt[_j]).total_seconds() > RSVP_BURST_MINUTES * 60:
                _j += 1
            _best = max(_best, _i - _j + 1)
        if _best / len(_rt) >= RSVP_BURST_SHARE:
            add_sig('sig4',
                    f"Sequential RSVP timing, tight: {_best} of {len(_rt)} guests RSVPed within {RSVP_BURST_MINUTES} minutes of each other",
                    f"{_best}/{len(_rt)} guests within {RSVP_BURST_MINUTES} minutes", f"{RSVP_BURST_MIN_GUESTS}+ guests with RSVP times and {round(100*RSVP_BURST_SHARE)}%+ within {RSVP_BURST_MINUTES} minutes (needs a partner)", True)

    # ── Signal 14: Sequential PIDs (profiled guests only as denominator) ────────
    # 55-99% of profiled = weight 3 corroborating (sig14_low, can score standalone)
    # 100% of profiled = weight 6 Warning-eligible standalone (sig14)
    pids = []
    for g in guests:
        try:
            pid = int(float(g.get('Platform Profile ID', '') or ''))
            if pid > 0:  # 0 = no profile (older Leads report format), blank = plus-one
                pids.append((pid, g))
        except (ValueError, TypeError):
            pass
    profiled_n = len(pids)  # denominator = profiled guests ONLY (plus-ones excluded)
    if profiled_n >= SEQ_MIN_PROFILED_GUESTS:
        ps = sorted(pids, key=lambda x: x[0])
        pid_vals = [p[0] for p in ps]
        sequential_pairs = sum(1 for i in range(len(pid_vals)-1) if pid_vals[i+1] - pid_vals[i] <= 2)
        total_pairs = len(pid_vals) - 1
        seq_pct = sequential_pairs / total_pairs if total_pairs > 0 else 0
        if seq_pct >= 1.0:
            add_sig('sig14',
                    f"Sequential guest Profile IDs (100% of profiled): {profiled_n}/{profiled_n} profiled guests fully sequential (gap≤2). Plus-ones excluded from calculation.",
                    f"100% ({profiled_n}/{profiled_n} profiled guests)", "100% of profiled guests", True)
        elif seq_pct >= 0.55:
            add_sig('sig14_low',
                    f"Sequential guest Profile IDs (55-99% of profiled): {round(100*seq_pct)}% of {profiled_n} profiled guests sequential (gap≤2). Plus-ones excluded from calculation.",
                    f"{round(100*seq_pct)}% ({profiled_n} profiled guests)", "55-99% of profiled guests", True)
        else:
            # Below threshold -- surface as unscored so reviewer sees it was checked
            add_sig('sig14_watch',
                    f"Sequential guest Profile IDs (below threshold): {round(100*seq_pct)}% of {profiled_n} profiled guests sequential (gap≤2). Threshold is 55%. Does not score.",
                    f"{round(100*seq_pct)}% ({profiled_n} profiled guests)", "55%+ to score", False)
    elif profiled_n == SEQ_MIN_PROFILED_GUESTS - 1:
        # Too few profiled guests to read a pattern (decided 2026-11-19, Pammie): surface it unscored so the reviewer sees it was checked
        add_sig('sig14_watch',
                f"Sequential guest Profile IDs: only {profiled_n} profiled guests, {SEQ_MIN_PROFILED_GUESTS} or more are needed. Does not score. Plus-ones excluded from calculation.",
                f"{profiled_n} profiled guests", f"requires {SEQ_MIN_PROFILED_GUESTS}+ profiled guests", False)
    elif profiled_n == 0:
        add_sig('sig14_none',
                f"Sequential guest Profile IDs: no profiled guests found -- all guests may be leads/plus-ones or Profile IDs not populated.",
                f"0 profiled guests", f"requires {SEQ_MIN_PROFILED_GUESTS}+ profiled guests", False)

    # ── Signal 9: Suspicious guest email domains (scores from 2026-10-18, needs pairing) ──
    # Known throwaway-mail domains (atomicmail.io, membermail.net, mailshield.org, ...) accept mail, so these
    # guests usually do NOT bounce and the bounce signals miss them. Scores 2 when 50%+ of all guests and
    # 2+ guests are on the list, and only with another signal (global pairing rule).
    sus = [g for g in guests if
           any(g.get('Campaign Member Email', '').lower().endswith('@' + d)
               for d in SUSPICIOUS_DOMAINS)]
    if n > 0 and len(sus) > 0:
        pct = len(sus) / n
        met9 = pct >= 0.5 and len(sus) >= 2
        add_sig('sig9',
                f"Suspicious guest email domains (known throwaway-mail services): {len(sus)}/{n} ({round(100*pct)}%)"
                + ("" if met9 else ". Below the 50% and 2-guest threshold: note only, does not score."),
                f"{round(100*pct)}% ({len(sus)}/{n} guests)", "50%+ of guests and 2+ guests; needs another signal", met9)

    # ── Signal 8: Clearly fake guest identities (scores from 2026-10-16) ──
    import re  # score_campaign also imports re locally further down, so bind it here too
    # Guest misuse per policy ("Fake +1s such as: Taylor Swift, Bing Bong"). One violation per dinner,
    # standalone, weight 2. First and last name are required on the platform, so a missing name is
    # NOT treated as fake. Patterns come from staff's original "Suspicious +1s" sheet.
    FAKE_NAMES = {
        'taylor swift', 'bing bong', 'mickey mouse', 'minnie mouse', 'john doe', 'jane doe', 'jack nicholson',
        'test user', 'test guest', 'fake user', 'fake guest', 'no name', 'anonymous', 'guest guest',
        'plus one', 'plus 1', 'my friend', 'a friend', 'friend friend', 'my dog', 'my cat',
    }
    FAKE_WORDS = {'guest', 'plus', 'friend', 'dog', 'test', 'unknown', 'tbd', 'anonymous', 'fake', 'myself',
                  'bitch', 'shit', 'fuck', 'pipi', 'poop', 'butt', 'boyfriend', 'girlfriend'}
    # Joke words that are also real surnames: only count them outside a one-word last name ("Lily Butt" is a real name).
    SURNAME_WORDS = {'butt'}
    def fake_reason(g):
        first = (g.get('First Name', '') or '').strip().lower()
        last = (g.get('Last Name', '') or '').strip().lower()
        if not first or not last:
            return None  # required fields; missing is a data issue, not a fake identity
        full = f"{first} {last}"
        words = set(re.findall(r"[a-z]+", full))
        if full in FAKE_NAMES: return 'known fake name'
        if first == last and len(first) > 2: return 'first name = last name'
        if len(first) == 1 and len(last) == 1: return 'initials only'
        if re.search(r"[0-9+]", full): return 'digits or "+" in name'
        if (len(first) > 2 and len(set(first)) == 1) or (len(last) > 2 and len(set(last)) == 1): return 'repeated letters'
        joke = words & FAKE_WORDS
        if joke - SURNAME_WORDS: return 'joke or placeholder word'
        if joke and not (len(last.split()) == 1 and set(re.findall(r"[a-z]+", last)) == joke and not (set(re.findall(r"[a-z]+", first)) & joke)):
            return 'joke or placeholder word'
        if len(full.split()) >= 5: return 'sentence instead of a name'
        return None
    fake_guests = [(g, fake_reason(g)) for g in guests]
    fake_guests = [(g, r) for g, r in fake_guests if r]
    if n > 0 and fake_guests:
        fake_pct = len(fake_guests) / n
        examples = '; '.join(
            f"{g.get('First Name','')} {g.get('Last Name','')}".strip() + f" ({r})"
            for g, r in fake_guests[:3])
        add_sig('sig8',
                f"Clearly fake guest identities: {len(fake_guests)}/{n} guests ({round(100*fake_pct)}%, all guests incl. +1s) -- e.g. {examples}."
                + (" Counts once per dinner." if fake_pct > 0.5 else " Below the more-than-50% threshold: note only, does not score."),
                f"{round(100*fake_pct)}% ({len(fake_guests)}/{n} guests)", ">50% of all guests incl. +1s", fake_pct > 0.5)

    # ── Signal 25 (NEW 2026-10-16): Guest or host listed as a +1 ──
    # A +1 whose name or email matches another guest at the same dinner (the guest added themselves,
    # often with a second email) or matches the host. The weekly report does not say which guest added
    # which +1, so each +1 is compared with every guest and the host at the dinner. One violation per dinner.
    import unicodedata
    def _norm_name(r):
        t = unicodedata.normalize('NFKD', f"{r.get('First Name','')} {r.get('Last Name','')}".lower())
        return ' '.join(re.findall(r"[a-z]+", t))
    def _email(r):
        return (r.get('Campaign Member Email', '') or '').strip().lower()
    def _local(e):
        return re.sub(r"[^a-z]", "", e.split('@')[0]) if '@' in e else ''
    def _is_plus_one(r):
        return (r.get('Member Status', '') or '').strip().lower() == 'guest of guest' or \
               (r.get('Contact ID', '') or '').startswith('00Q')
    plus_ones = [g for g in guests if _is_plus_one(g)]
    people = [('guest', g) for g in guests if not _is_plus_one(g)] + ([('host', host)] if host else [])
    matches = []
    for p in plus_ones:
        pn, pe = _norm_name(p), _email(p)
        pl = _local(pe)
        for role, other in people:
            on, oe = _norm_name(other), _email(other)
            how = None
            if pn and pn == on and len(pn.split()) >= 2: how = 'same name'
            elif pe and pe == oe: how = 'same email'
            elif pl and len(pl) >= 6 and pl == _local(oe): how = 'same email name'
            if how:
                matches.append(f"{role} {other.get('First Name','')} {other.get('Last Name','')}".strip() + f" ({how})")
                break
    if matches and n > 0:
        m_pct = len(matches) / n
        add_sig('sig25',
                f"Guest or host listed as a +1: {len(matches)}/{n} guests ({round(100*m_pct)}%, all guests incl. +1s) match someone at this dinner -- " + '; '.join(matches[:3]) + "."
                + (" Counts once per dinner." if m_pct > 0.5 else " Below the more-than-50% threshold: note only, does not score."),
                f"{round(100*m_pct)}% ({len(matches)}/{n} guests)", ">50% of all guests incl. +1s", m_pct > 0.5)


    # ── Signal 16: Privacy email domain + no hard bounce (needs pairing) ──────
    # Guests using known privacy domains (not already in SUSPICIOUS_DOMAINS) with no bounce
    PRIVACY_DOMAINS = {'protonmail.com', 'proton.me', 'pm.me', 'tutanota.com',
                       'tuta.io', 'guerrillamail.com', 'sharklasers.com',
                       'guerrillamailblock.com', 'grr.la', 'guerrillamail.info'}
    # Hidden emails (policy: "Hidden emails for guest AND +1 accounts"): Apple's Hide My Email addresses
    # (two random words plus a short code at icloud.com, e.g. thymes.tarps.0c@icloud.com) and Sign in with
    # Apple relay addresses. Using the feature is legitimate, so these count only here: weight 1, no bounce,
    # needs 50%+ of guests and 2+ guests, and needs another signal to score (decided 2026-10-16).
    def is_hidden_email(email):
        e = (email or '').strip().lower()
        if '@' not in e: return False
        local, dom = e.split('@', 1)
        if dom == 'privaterelay.appleid.com': return True
        if dom != 'icloud.com': return False
        if not re.search(r'[-._]', local) or len(local) > 28: return False
        if len(re.findall(r'[a-z]{3,}', local)) < 2: return False
        if not (1 <= len(re.findall(r'[0-9]', local)) <= 3): return False
        return bool(re.search(r'(^[0-9]{1,3}[a-z]|[-._][0-9][-._a-z]|[a-z][0-9][a-z]$|[0-9][a-z]$|[a-z][0-9]$|[-._][0-9]{2}$|[a-z]{3,}[0-9]{2}$)', local))
    privacy_guests = [g for g in guests if
                      (any(g.get('Campaign Member Email','').lower().endswith('@' + d) for d in PRIVACY_DOMAINS)
                       or is_hidden_email(g.get('Campaign Member Email','')))
                      and not g.get('Mandrill Bounce Reason','').strip()]
    if n > 0 and len(privacy_guests) > 0:
        pct = len(privacy_guests) / n
        met = pct >= 0.5 and len(privacy_guests) >= 2
        add_sig('sig16',
                f"Privacy or hidden email addresses with no bounce (Proton, Tuta, Apple Hide My Email): {len(privacy_guests)}/{n} ({round(100*pct)}%)",
                f"{round(100*pct)}% ({len(privacy_guests)}/{n} guests)", "50%+ and ≥2 guests", met)

    # ── Signal 20: Multiple future dinners posted immediately (standalone) ─────
    # Count from the CSV: how many dinners does this host have with a future start date
    host_contact_id = host.get('Contact ID', '') if host else ''
    if host_contact_id:
        review_date_str = REVIEW_DATE.strftime('%m/%d/%Y')
        future_count = host.get('_future_dinner_count', 0)
        if future_count >= 3:
            add_sig('sig20',
                    f"Multiple future dinners posted: {future_count} upcoming dinners",
                    f"{future_count} future dinners", "3+ future dinners posted", True)

    # ── Signal: Pending guests on manual approve dinner (needs pairing) ─────────
    # Only applies to Manual Approve dinners that have at least one Attended guest.
    # A host who manually approved some guests but left 50%+ pending is concerning --
    # pattern seen in fraud cases where fake guests are accepted and real ones ignored.
    is_manual_approve = str(camp.get('privacy', '')).strip().lower() == 'manual approve'
    if is_manual_approve and n >= 3:
        attended_guests = [g for g in guests if g.get('Member Status', '').lower() == 'attended']
        pending_guests = [g for g in guests if g.get('Member Status', '').lower() == 'pending']
        if len(attended_guests) >= 1 and len(pending_guests) >= 1:
            pending_pct = len(pending_guests) / n
            if pending_pct >= 0.50:
                add_sig('sig_pending',
                        f"Manual approve dinner: {len(pending_guests)}/{n} guests left Pending while {len(attended_guests)} were accepted ({round(100*pending_pct)}% pending). Needs pairing.",
                        f"{round(100*pending_pct)}% ({len(pending_guests)}/{n} guests pending)",
                        "50%+ pending on manual approve dinner with at least 1 accepted", True)

    # ── Signal 21: Reports from other users / user reports (standalone) ─────────
    # Problem flag alone does NOT score -- surfaces as context only
    # T&S-specific Further Review Reason = standalone score
    # User reports (future: platform reporting function) = standalone score
    problem_flag = host.get('Problem Flag', '').strip() in ('1', '1.0') if host else False
    further_review = host.get('Further Review Reason', '').strip() if host else ''
    ts_flag_phrases = ['trust & safety', 'misuse', 'fraud', 'suspicious', 'report']
    further_is_ts = any(p in further_review.lower() for p in ts_flag_phrases)
    if further_is_ts:
        # T&S-specific review reason = scores as standalone
        add_sig('sig21',
                f"T&S review flag: {further_review[:100]}",
                "T&S-specific further review reason present", "Any", True)
    elif problem_flag:
        # Problem flag alone = does not score, surfaces as anomaly note only
        pass  # anomaly note added in build_bullets

    # ── Signal 7: Same IP across guests (needs pairing, 80%+, min 3 guests) ──
    guest_ips = [g.get('RSVP IP', '').strip() for g in guests if g.get('RSVP IP', '').strip()]
    if n >= 3 and guest_ips:
        ip_counts = collections.Counter(guest_ips)
        top_ip, top_ip_count = ip_counts.most_common(1)[0]
        ip_pct = top_ip_count / n
        # Only score if 3+ guests share the IP (not just 1-2)
        met = ip_pct >= 0.80 and top_ip_count >= 3
        add_sig('sig7',
                f"Same IP across guests: {top_ip_count}/{n} ({round(100*ip_pct)}%) share IP {top_ip}",
                f"{round(100*ip_pct)}% ({top_ip_count}/{n} guests)", "80%+ and ≥3 guests sharing (min 3 guests total)", met)


    # ── Signal 11: Host/guest email similarity (needs pairing, 50%+) ──────────
    # Only meaningful when host uses a non-common domain shared with guests
    # Privacy domains are used by many unrelated people -- shared domain alone is not meaningful
    COMMON_DOMAINS = {'gmail.com', 'yahoo.com', 'hotmail.com', 'outlook.com',
                      'icloud.com', 'aol.com', 'me.com', 'live.com', 'msn.com',
                      'mac.com', 'ymail.com', 'googlemail.com',
                      'proton.me', 'protonmail.com', 'tutanota.com', 'tutamail.com',
                      'hey.com', 'fastmail.com', 'pm.me'}
    host_email = host.get('Campaign Member Email', '').lower().strip() if host else ''
    if host_email and '@' in host_email:
        host_domain = host_email.split('@')[1]
        host_local = host_email.split('@')[0]
        # Only flag if host uses a non-common domain, or if local parts are suspiciously similar
        similar_guests = []
        for g in guests:
            g_email = g.get('Campaign Member Email', '').lower().strip()
            if not g_email or '@' not in g_email: continue
            g_domain = g_email.split('@')[1]
            g_local = g_email.split('@')[0]
            # Same non-common domain
            if g_domain == host_domain and host_domain not in COMMON_DOMAINS:
                similar_guests.append(g_email)
            # Or very similar local part (e.g. host123@gmail, guest124@gmail)
            elif len(host_local) > 5 and len(g_local) > 5:
                shared = sum(1 for a, b in zip(host_local, g_local) if a == b)
                if shared / max(len(host_local), len(g_local)) >= 0.85:
                    similar_guests.append(g_email)
        if n > 0 and len(similar_guests) >= 2:
            pct = len(similar_guests) / n
            met = pct > 0.5
            add_sig('sig11',
                    f"Host/guest email similarity: {len(similar_guests)}/{n} ({round(100*pct)}%) guests share username pattern with host ({host_email})",
                    f"{round(100*pct)}% ({len(similar_guests)}/{n} guests)", ">50% and ≥2 guests (username pattern match, non-common domain)", met)

    # ── Signal 10: Suspicious phone number patterns (needs pairing, 50%+) ─────
    # Sequential or patterned phone numbers suggest bulk account creation
    phone_numbers = [g.get('Phone', '').strip() for g in guests if g.get('Phone', '').strip()]
    if len(phone_numbers) >= 3:
        # Extract last 4 digits and check for sequential patterns
        def last4(p):
            digits = ''.join(c for c in p if c.isdigit())
            return digits[-4:] if len(digits) >= 4 else None
        last4s = [last4(p) for p in phone_numbers if last4(p)]
        if len(last4s) >= 3:
            # Check for sequential last 4 digits (e.g. 5551, 5552, 5553)
            sorted_nums = sorted(set(int(x) for x in last4s if x.isdigit()))
            sequential = 0
            for i in range(1, len(sorted_nums)):
                if sorted_nums[i] - sorted_nums[i-1] <= 2:
                    sequential += 1
            pct_seq = (sequential + 1) / len(last4s) if last4s else 0
            # Also check same prefix (first 6 digits match across guests)
            prefixes = [''.join(c for c in p if c.isdigit())[:6] for p in phone_numbers]
            prefix_counts = collections.Counter(p for p in prefixes if len(p) == 6)
            top_prefix_count = prefix_counts.most_common(1)[0][1] if prefix_counts else 0
            prefix_pct = top_prefix_count / n if n > 0 else 0
            met = (pct_seq >= 0.5 or prefix_pct >= 0.5) and n >= 3
            if met or pct_seq >= 0.3 or prefix_pct >= 0.3:
                add_sig('sig10',
                        f"Suspicious phone patterns: {round(100*max(pct_seq, prefix_pct))}% sequential or shared-prefix phones",
                        f"{round(100*max(pct_seq, prefix_pct))}% pattern match", "50%+ sequential or shared prefix (min 3 guests)", met)

    # ── Signal 5: Known VPN/proxy IP (needs pairing) ──────────────────────────
    # Check guest IPs against known VPN/datacenter ranges
    # Common VPN/proxy subnets -- not exhaustive but catches obvious cases
    KNOWN_VPN_PREFIXES = {
        '104.16.', '104.17.', '104.18.', '104.19.',  # Cloudflare
        '162.158.', '172.64.', '172.65.', '172.66.', '172.67.',  # Cloudflare
        '10.', '192.168.', '172.16.',  # Private/internal (spoofed)
        '155.117.',  # Known VPN range from prior investigations
        '45.14.', '45.15.',  # Common VPN datacenter ranges
        '185.220.',  # Tor exit nodes
        '194.165.',  # Common proxy range
    }
    vpn_guests = []
    for g in guests:
        ip = g.get('RSVP IP', '').strip()
        if ip and any(ip.startswith(pfx) for pfx in KNOWN_VPN_PREFIXES):
            vpn_guests.append(ip)
    if n > 0 and len(vpn_guests) > 0:
        pct = len(vpn_guests) / n
        met = pct >= 0.3 and len(vpn_guests) >= 2
        add_sig('sig5',
                f"Known VPN/proxy IPs detected: {len(vpn_guests)}/{n} ({round(100*pct)}%) guests",
                f"{round(100*pct)}% ({len(vpn_guests)}/{n} guests)", "30%+ and ≥2 guests from known VPN ranges", met)

    # ── Signal 17: AI Not Pass (needs any guest integrity signal) ───────────
    ai_flag = host.get('AI Not Pass Summary', '') if host else ''
    if ai_flag:
        # Reason 6 (Privacy Type Does Not Match) never scores Signal 17.
        # If the only reason is Reason 6, surface as a note only -- do not score.
        import re
        reasons = re.findall(r'\b(\d+):', ai_flag)
        reason6_only = reasons == ['6'] or (ai_flag.strip().startswith('6:') and '1:' not in ai_flag and '2:' not in ai_flag and '3:' not in ai_flag and 'Not Nourishing' not in ai_flag)
        # Audience and eligibility flags never score Signal 17 (2026-10-21): Out of Demo (incl. BORDERLINE)
        # is about who the dinner is for, not the description itself. If every reason on the flag is Reason 6
        # or Out of Demo, show it as a program team referral note. Kids or family audience flags join this list
        # once a flag label for them exists (none in the 10/21 data; kids policy pending). Matching free text
        # for "kid" or "family" would catch quoted descriptions, so it is deliberately not done.
        # Extended 2026-10-21 (Pammie): Birthday Party, Not on a Friday Night, Payment Method = Invoice,
        # and Platform Feedback Request are not about AI-generated or templated text either. Inappropriate
        # still scores (Pammie, 2026-10-21): it should keep flagging for the agent.
        # A reason that names a description problem (copy/paste, filler, not reading as Shabbat, a matched
        # prior dinner) always scores, even if its quoted text happens to contain one of the words below.
        NON_DESCRIPTION_MARKERS = ('out of demo', 'privacy type does not match', 'birthday party',
                                   'not on a friday', 'payment method', 'platform feedback')
        DESCRIPTION_MARKERS = ('copy/paste', 'filler', 'not reading as', 'prior dinner', 'matched', 'matches', 'templat')
        parts = [p.strip().lower() for p in re.split(r';', ai_flag) if p.strip()]
        def _non_desc(p):
            return any(m in p for m in NON_DESCRIPTION_MARKERS) and not any(m in p for m in DESCRIPTION_MARKERS)
        audience_only = bool(parts) and all(_non_desc(p) for p in parts)
        if reason6_only or audience_only:
            add_sig('sig17',
                    f"Not scored -- program team referral note (audience, eligibility or privacy flag only): {ai_flag[:80]}",
                    "AI Not Pass flag present", "Description flags only; audience flags never score", False)
        else:
            has_gi = any(raw.get(k, {}).get('threshold_met') for k in GUEST_INTEGRITY_SIGNALS)
            # 2026-12-10 (Pammie, option B): when the only description reason is "Not Reading as a Shabbat" the signal weighs +1, not +3.
            # That reason is a judgement about fit, not evidence of copied or templated text. Copy/Paste, Filler or Need to Elevate,
            # a matched prior dinner and templated text still weigh +3, alone or beside it.
            _desc_parts = [p for p in parts if any(m in p for m in DESCRIPTION_MARKERS)]
            _only_not_reading = bool(_desc_parts) and all(
                'not reading as' in p and not any(m in p for m in DESCRIPTION_MARKERS if m != 'not reading as') for p in _desc_parts)
            _w17 = 1 if _only_not_reading else SIGNAL_WEIGHTS['sig17']
            add_sig('sig17',
                    f"AI-generated or templated description: {ai_flag[:80]}",
                    "AI Not Pass flag present" + (" (Not Reading as a Shabbat only: weight 1)" if _only_not_reading else ""),
                    "Needs guest integrity signal", has_gi, contribution=(_w17 if has_gi else 0))
            raw['sig17']['weight'] = _w17

    # ── Signal 15, from the lookup history (2026-11-04, Pammie) ─────────────────
    _hh = LOOKUP_HISTORY.get(((host or {}).get('Contact ID') or '')[:15])
    if _hh:
        _na = _hh['addresses']
        add_sig('sig15',
                f"Recycled bounced guest list: {_na} guest address{'es' if _na != 1 else ''} at 2 or more of this host's dinners in the last year, all with a recorded bounce (lookup history query)",
                f"{_na} address{'es' if _na != 1 else ''}, {(str(_hh['min']) + ' to ' + str(_hh['max'])) if _hh['min'] != _hh['max'] else str(_hh['max'])} dinners each", "Same exact email at 2+ dinners and bouncing", True)

    # ── Apply pairing rules ──────────────────────────────────────────────────
    # Step 1: which signals met their threshold?
    threshold_met = {k for k, v in raw.items() if v['threshold_met']}
    guest_integrity_met = threshold_met & GUEST_INTEGRITY_SIGNALS
    device_met = threshold_met & {'sig1', 'sig2', 'sig3'}

    scored = {}
    for key, sig in raw.items():
        if not sig['threshold_met']:
            scored[key] = {**sig, 'score_contribution': 0}
            continue
        if key in STANDALONE:
            scored[key] = sig
        elif key in HOUSEHOLD_NETWORK_SIGNALS:
            # Device and IP matches need a bad or fake guest signal (Pammie, 2026-10-22)
            if threshold_met & FAKE_GUEST_SIGNALS:
                scored[key] = sig
            else:
                scored[key] = {**sig, 'score_contribution': 0}
        elif key == 'sig11':
            # Email similarity needs guest integrity or device signal
            if guest_integrity_met or device_met:
                scored[key] = sig
            else:
                scored[key] = {**sig, 'score_contribution': 0}
        elif key == 'sig4':
            # RSVP timing is very tight on purpose (Pammie, 2026-11-05): it needs a bad or fake guest signal as its partner, never only a
            # device, IP or privacy match that does not score by itself
            if threshold_met & RSVP_BURST_PARTNERS:
                scored[key] = sig
            else:
                scored[key] = {**sig, 'score_contribution': 0}
        elif key in ('sig17', 'sig16'):
            # AI description and privacy domain need at least one guest integrity signal
            if guest_integrity_met:
                scored[key] = sig
            else:
                scored[key] = {**sig, 'score_contribution': 0}
        else:
            # All other non-standalone signals: need at least one OTHER threshold_met signal
            companions = threshold_met - {key}
            if 'sig4' in companions and not (threshold_met & RSVP_BURST_PARTNERS):
                companions = companions - {'sig4'}             # a RSVP burst that does not score cannot pair another signal
            if companions:
                scored[key] = sig
            else:
                scored[key] = {**sig, 'score_contribution': 0}

    return scored


def compute_total_score(scored_signals):
    return sum(v['score_contribution'] for v in scored_signals.values())


def tier_from_score(score):
    if score >= 18:
        return 'suspension'
    elif score >= 9:
        return 'warning_dnn'
    elif score >= 1:
        return 'warning'
    return None


def build_collapsed_summary(host_name, score, scored_signals, nourishment, address):
    """Build collapsed summary purely from structured data -- no free text."""
    triggered = [v for v in scored_signals.values() if v['triggered'] and v['score_contribution'] > 0]
    top_sigs = ' · '.join(v['name'].replace(' on guest emails', '').replace(' across guests', '')
                           for v in sorted(triggered, key=lambda x: -x['score_contribution'])[:2])
    addr_city = address.split(',')[1].strip() if address and ',' in address else ''
    parts = [f"Score {score}", top_sigs]
    if nourishment and nourishment != '$0 (Contact)':
        parts.append(nourishment)
    if addr_city:
        parts.append(addr_city)
    return ' · '.join(p for p in parts if p)


def compute_confidence(scored_signals):
    """Confidence from the signal hierarchy. High = a high-confidence standalone signal at threshold;
    Medium = 2+ corroborating signals; Low = one. Returns (label, reason)."""
    triggered = sorted(
        [v for v in scored_signals.values() if v['triggered'] and v['score_contribution'] > 0],
        key=lambda x: -x['score_contribution']
    )
    standalone_triggered = [v for v in triggered if v.get('sig_key') in HIGH_CONFIDENCE_STANDALONE]
    corroborating_count = len([v for v in triggered if v.get('sig_key') not in HIGH_CONFIDENCE_STANDALONE])
    if standalone_triggered:
        conf = "High"
        sig_name = standalone_triggered[0]['name'].lower()
        if 'bounce' in sig_name:
            reason = "Hard bounces are high-confidence. Guest emails confirmed non-existent."
        elif 'profile id' in sig_name or 'sequential' in sig_name:
            reason = "100% sequential guest Profile IDs is high-confidence evidence of batch account creation."
        elif 'host and guest' in sig_name or 'host/guest' in sig_name:
            reason = "Shared device fingerprint between host and guest is high-confidence."
        elif 'report' in sig_name:
            reason = "Reports from other users add credibility and warrant immediate investigation."
        else:
            reason = f"{standalone_triggered[0]['name']} is a high-confidence signal."
    elif corroborating_count >= 2:
        conf = "Medium"
        reason = "Multiple corroborating signals present. No single high-confidence signal."
    else:
        conf = "Low"
        reason = "Single corroborating signal only. Exhaust alternative explanations before actioning."
    return conf, reason


def high_confidence_keys(scored_signals):
    """Keys of the scored signals that make a case High confidence."""
    return sorted(k for k, v in scored_signals.items()
                  if v.get('triggered') and v.get('score_contribution', 0) > 0 and v.get('sig_key') in HIGH_CONFIDENCE_STANDALONE)


def build_bullets(host_data, scored_signals, score, tier, sf_contact):
    """Build 3-5 bullets from structured data. No copy-paste between hosts."""
    bullets = []
    triggered = sorted(
        [v for v in scored_signals.values() if v['triggered'] and v['score_contribution'] > 0],
        key=lambda x: -x['score_contribution']
    )

    conf, reason = compute_confidence(scored_signals)
    bullets.append(f"**Confidence: {conf}.** {reason}")

    # Top signal bullets (max 2)
    for v in triggered[:2]:
        bullets.append(f"**{v['name']}:** {v['observed']}.")

    # Financial bullet
    nourishment = host_data.get('_sf_nourishment', 'pending Contact verification')
    bullets.append(f"**Nourishment received:** {nourishment}.")

    # Suspension-specific / anomaly bullet
    suspended = host_data.get('_sf_suspended', False)
    dnn = host_data.get('_sf_dnn', False)
    prior_cases = host_data.get('_sf_prior_cases')
    if suspended:
        bullets.append("**⚠ Active suspension** -- hosted while suspended. Immediate action required.")
    elif dnn:
        bullets.append("**Active DNN** -- hosted while Do Not Nourish is set. Hold Nourishment on this dinner.")
    elif prior_cases and int(prior_cases or 0) > 0:
        bullets.append(f"**Prior T&S cases: {prior_cases}.** Review before actioning -- escalation rule may apply.")

    return bullets[:5]


def build_score_breakdown(scored_signals, total_score):
    """Build human-readable score breakdown string."""
    parts = []
    for v in sorted(scored_signals.values(), key=lambda x: -x['score_contribution']):
        if v['score_contribution'] > 0:
            parts.append(f"{v['name']} (+{v['score_contribution']})")
    if not parts:
        return f"Score: {total_score}"
    return ' + '.join(parts) + f' = {total_score}'


SIG_NAMES = {
    'sig1': 'Shared device fingerprint host and guest',
    'sig2': 'Cross-dinner device fingerprint match',
    'sig3': 'Same device fingerprint across guests',
    'sig4': 'Sequential RSVP timing, tight',
    'sig5': 'VPN use across multiple guests/hosts',
    'sig6': 'Geographic mismatch',
    'sig7': 'Same IP across guests',
    'sig8': 'Clearly fake guest identities',
    'sig25': 'Guest or host listed as a +1',
    'sig9': 'Suspicious guest email patterns',
    'sig10': 'Suspicious phone number patterns',
    'sig11': 'Host/guest email similarity',
    'sig12': 'Guest email bounces (75%+)',
    'sig12_low': 'Guest email bounces (50-74%)',
    'sig14': 'Sequential guest Profile IDs (100%)',
    'sig14_low': 'Sequential guest Profile IDs (55-99%)',
    'sig15': 'Recycled bounced guest list',
    'sig16': 'Privacy domain, no bounce',
    'sig24': 'Unrecognized domains on non-bounced guests (half or more bounced)',
    'sig17': 'AI-generated or templated description',
    'sig18': 'Description quality degradation over time',
    'sig19': 'Privacy type mismatch',
    'sig14_watch': 'Sequential guest Profile IDs (below threshold)',
    'sig14_none': 'Sequential guest Profile IDs (no profiled guests)',
    'sig20': 'Multiple future dinners posted immediately',
    'sig_pending': 'Pending guests on manual approve dinner',
    'sig21': 'Reports from other users',
    'sig22': 'Deliberate activity to defraud the program',
    'sig23': 'Deliberate identity change',
    'sig_addr': 'Same dinner address as another host this week',
    'sig_chain': 'Host Profile ID chain',
    'sig_cdev': 'Dinner-creation device shared across hosts',
}


def build_signals_array(scored_signals):
    """Build signals array for JSON -- includes all triggered + key non-triggered."""
    out = []
    # Triggered first
    for key, v in sorted(scored_signals.items(),
                         key=lambda x: -x[1]['score_contribution']):
        if v['triggered']:
            out.append({
                'name': v['name'],
                'triggered': True,
                'weight': v['weight'],
                'observed': v['observed'],
                'desc': v.get('desc', ''),
                'threshold': v['threshold'],
                'threshold_met': v['threshold_met'],
                'score_contribution': v['score_contribution'],
            })
    # Non-triggered (threshold not met or not paired)
    for key, v in sorted(scored_signals.items(), key=lambda x: x[0]):
        if not v['triggered']:
            out.append({
                'name': v['name'],
                'triggered': False,
                'weight': v['weight'],
                'observed': v.get('observed', None),
                'threshold': v['threshold'],
                'threshold_met': False,
                'score_contribution': 0,
            })
    return out


def build_case_json(cid, camp, scored_signals, score, tier, sf_data=None):
    """
    Build a single case JSON object.
    sf_data: dict with Salesforce Contact fields (or None if not queried).
    All fields derived from structured data -- no free text copying between cases.
    """
    host = camp['host']
    host_name = (host.get('First Name', '') + ' ' + host.get('Last Name', '')).strip() if host else 'Unknown'
    host_id_15 = host.get('Contact ID', '') if host else ''

    # Use SF-returned 18-char ID if available, else convert
    if sf_data and sf_data.get('Id'):
        host_id_18 = sf_data['Id']
    else:
        host_id_18 = sf_15_to_18(host_id_15)

    sf_url = SF_BASE.format(host_id_18)

    # Nourishment -- read from CSV first, fall back to SF Contact if available
    nourishment_lifetime = None
    nourishment_eligible = None
    nourishment_requested = None

    # Try CSV first (always available)
    if host:
        try:
            csv_received = host.get('Total Nourishment Received', '')
            if csv_received and str(csv_received).strip() not in ('', 'nan'):
                nourishment_lifetime = float(str(csv_received).replace('$','').replace(',',''))
        except (ValueError, TypeError):
            pass
        try:
            csv_eligible = host.get('Total Eligible Nourishment', '')
            if csv_eligible and str(csv_eligible).strip() not in ('', 'nan'):
                nourishment_eligible = float(str(csv_eligible).replace('$','').replace(',',''))
        except (ValueError, TypeError):
            pass
        try:
            csv_requested = host.get('Requested Nourishment', '')
            if csv_requested and str(csv_requested).strip() not in ('', 'nan'):
                nourishment_requested = float(str(csv_requested).replace('$','').replace(',',''))
        except (ValueError, TypeError):
            pass

    # SF Contact overrides CSV for lifetime figure (more reliable)
    if sf_data and sf_data.get('Total_Nourishment_Received__c') is not None:
        nourishment_lifetime = sf_data['Total_Nourishment_Received__c']

    # Format display strings
    nourishment = f"${nourishment_lifetime:,.0f}" if nourishment_lifetime is not None else 'not available'
    nourishment_eligible_str = f"${nourishment_eligible:,.0f}" if nourishment_eligible is not None else 'not available'
    nourishment_requested_str = f"${nourishment_requested:,.0f}" if nourishment_requested is not None else 'not available'

    suspended = bool(sf_data.get('Suspended_Flag__c')) if sf_data else False
    dnn = bool(sf_data.get('Do_Not_Nourish__c')) if sf_data else False
    flag = bool(sf_data.get('Flag__c')) if sf_data else False
    flag_reason = sf_data.get('Flag_Reason__c', '') if sf_data else ''
    prior_cases = sf_data.get('Number_of_T_S_Cases__c') if sf_data else None
    dinners_hosted = sf_data.get('Number_of_times_hosted__c') if sf_data else None
    benchmark = bool(sf_data.get('Had_Benchmark_Checkin__c')) if sf_data else None
    app_date = _effective_app_date(sf_data, host)

    # Future dinners from Pass 2
    future_list = sf_data.get('_future_dinners', []) if sf_data else []
    future_count = len(future_list)
    future_dinners_str = str(future_count) if future_count > 0 else '0'

    # New host check
    new_host = False
    if app_date:
        try:
            app_dt = datetime.strptime(str(app_date)[:10], '%Y-%m-%d')
            new_host = (REVIEW_DATE - app_dt).days <= 90
        except:
            pass

    # Tenure -- use Host Application Date only
    tenure_str = 'unknown'
    if app_date:
        try:
            app_dt = datetime.strptime(str(app_date)[:10], '%Y-%m-%d')
            delta = REVIEW_DATE - app_dt
            tenure_str = f"{delta.days // 30} months" if delta.days >= 30 else f"{delta.days} days"
        except:
            pass

    # Merge sf_data into host_data for bullet building
    host_data = {
        '_sf_nourishment': nourishment,
        '_sf_suspended': suspended,
        '_sf_dnn': dnn,
        '_sf_prior_cases': prior_cases,
    }

    bullets = build_bullets(host_data, scored_signals, score, tier, sf_url)
    collapsed = build_collapsed_summary(host_name, score, scored_signals, nourishment, camp.get('address',''))
    breakdown = build_score_breakdown(scored_signals, score)

    # Anomaly flags as additional bullets
    anomaly_notes = []
    if flag and flag_reason:
        anomaly_notes.append(f"Existing flag: {flag_reason}")
    if dinners_hosted and app_date:
        try:
            _app_dt = datetime.strptime(str(app_date)[:10], '%Y-%m-%d')
            _days_since_app = (REVIEW_DATE - _app_dt).days
            if _days_since_app < 30 and int(dinners_hosted or 0) > 10:
                anomaly_notes.append(f"Host approved {_days_since_app} days ago but has {int(dinners_hosted)} dinners -- very new host with high dinner count.")
        except:
            pass

    # sig22 pattern surfacing -- flag if multiple high-weight signals co-occur with suspicious domain
    triggered_sigs = {k for k, v in scored_signals.items() if v.get('triggered') and v.get('score_contribution', 0) > 0}
    has_device = bool(triggered_sigs & {'sig1', 'sig2', 'sig3'})
    has_guest_integrity = bool(triggered_sigs & {'sig12', 'sig14', 'sig9', 'sig8'})
    has_suspicious_host = host and any(
        host.get('Campaign Member Email', '').lower().endswith('@' + d)
        for d in SUSPICIOUS_DOMAINS
    ) if host else False
    if has_device and has_guest_integrity and has_suspicious_host:
        anomaly_notes.append("Pattern consistent with sig22 (deliberate activity to defraud): device signals + guest integrity signals + suspicious host email domain co-occurring. Staff judgment required.")
    for note in anomaly_notes:
        bullets.append(f"**Anomaly:** {note}")

    # High-Nourishment coaching candidate: Warning tier only (a higher T&S tier wins and is handled as a normal case).
    # Lifetime Nourishment is the Salesforce Contact value when Pass 2 supplied it, otherwise the report column.
    _meets_coaching_bars = bool(tier == 'warning' and score >= HIGH_NOURISHMENT_MIN_SCORE
                                and nourishment_lifetime is not None
                                and nourishment_lifetime >= HIGH_NOURISHMENT_THRESHOLD)
    high_nourishment = bool(COACHING_PATH_ENABLED and _meets_coaching_bars)
    coaching_paused_candidate = bool(_meets_coaching_bars and not COACHING_PATH_ENABLED)
    _n_source = 'Salesforce Contact' if (sf_data and sf_data.get('Total_Nourishment_Received__c') is not None) else 'report column (verify in Salesforce)'
    high_nourishment_note = (
        f"Warning score {score} with {nourishment} total Nourishment received ({_n_source}). "
        f"Candidate for the $2,500+ coaching path (Shabbat Journey call, Do Not Nourish until the call) instead of a standard Warning email."
    ) if high_nourishment else None
    if high_nourishment:
        bullets.insert(0, f"**High-Nourishment coaching candidate:** {high_nourishment_note}")
    if coaching_paused_candidate:
        bullets.insert(0, f"**Coaching path paused:** Warning score {score} with {nourishment} total Nourishment received would normally be a coaching "
                          f"candidate. The path is paused, so this is a standard Warning (the existing Warning email, no restriction).")

    return {
        'id': f"case-{cid}",
        'name': host_name,
        'dinner_name': camp.get('name', ''),
        'dinner_description': (camp.get('description', '') or ''),
        'guest_count': len([g for g in camp.get('guests', []) if g.get('Member Status','').lower() != 'host']),
        'campaign_id': cid,
        'confidence': compute_confidence(scored_signals)[0],
        'high_confidence_signals': high_confidence_keys(scored_signals),
        'opportunities': get_opportunities(camp),
        'email': sf_data.get('Email', host.get('Campaign Member Email', '')) if sf_data else host.get('Campaign Member Email', ''),
        'contact_id': host.get('Contact ID', '') if host else '',
        'platform_profile_id': sf_data.get('Platform_Profile_ID__c', '') if sf_data else '',
        # BE = the dinner's backend events page, keyed on the report's Platform ID (Campaign.PlatformID__c,
        # the dinner's ID; confirmed by Pammie 2026-10-21). The host's backend profile page is profile_url.
        'be_url': (lambda _p: f"https://api.onetable.org/cp/events/{_p}" if _p else '')(str((host or {}).get('Platform ID', '') or '').split('.')[0]),
        # Host's backend profile page: Salesforce Platform_Profile_ID__c when Pass 2 supplied it, else the report's Platform Profile ID column
        'profile_url': (lambda _p: f"https://api.onetable.org/cp/profiles/{_p}" if _p else '')(str((sf_data or {}).get('Platform_Profile_ID__c') or (host or {}).get('Platform Profile ID', '') or '').split('.')[0]),
        'tier': tier,
        'is_cluster': False,
        'score': score,
        'sf_url': sf_url,
        'nourishment_received': nourishment,
        # The host's own words (2026-10-22): shown on the card as context only, never scored. Platform Bio fills only after staff
        # sync the profile from the backend, so a blank bio is flagged and the card links the profile.
        'core_value': ((host or {}).get('Core Value (Welcome Video)', '') or '').strip()[:600],
        'platform_bio': ((host or {}).get('Platform Bio', '') or '').strip()[:900],
        'bio_blank': not ((host or {}).get('Platform Bio', '') or '').strip(),
        'high_nourishment': high_nourishment,
        'high_nourishment_note': high_nourishment_note,
        'coaching_paused_candidate': coaching_paused_candidate,
        'nourishment_eligible_this_dinner': nourishment_eligible_str,
        'nourishment_requested': nourishment_requested_str,
        'future_dinners': future_dinners_str,
        'future_dinners_list': [{'id': d['id'], 'name': d['name'], 'date': d['date'], 'prior_status': d['status'], 'nourishment_sent': d.get('nourishment_sent', False)} for d in future_list],
        'suspended': suspended,
        'dnn': dnn,
        'collapsed_summary': collapsed,
        'bullets': bullets[:5],
        'signals': build_signals_array(scored_signals),
        'score_breakdown': breakdown,
        'host_context': None if (tier == 'warning' and not sf_data) else {
            'tenure': tenure_str,
            'dinners_hosted': str(int(dinners_hosted)) if dinners_hosted is not None else 'pending',
            'nourishment_received': nourishment,
            'future_dinners': future_dinners_str,
            'dnn': 'Yes · active' if dnn else 'No',
            'benchmark_call': ('Yes' if benchmark else 'No') if benchmark is not None else 'pending',
            'prior_ts_cases': str(int(prior_cases)) if prior_cases is not None else 'pending',
            'suspended': 'Yes · active' if suspended else 'No',
            'new_host': f"Yes · approved {app_date}" if new_host and app_date else ('No' if not new_host else 'pending'),
            'unique_guests_12mo': str(int(sf_data['Unique_Guests_Last_12_Months__c'])) if sf_data and sf_data.get('Unique_Guests_Last_12_Months__c') is not None else (host.get('Unique guests', '').strip() or 'pending'),
        },
        'cluster_note': None,
        'cluster_hosts': [],
        'open_ts_cases': [c for c in (sf_data.get('_open_ts_cases', []) if sf_data else []) if _truly_open(c)],
        'prior_ts_cases_list': [c for c in (sf_data.get('_open_ts_cases', []) if sf_data else []) if not _truly_open(c)],
    }


def detect_clusters(scored_cases, campaigns, cross_dinner_fps):
    """
    Identify clusters: hosts sharing cross-dinner FP + at least one other signal.
    Returns list of cluster groups (each group is a list of cids).
    """
    # Build FP -> [cid] map for scored cases only
    # Includes dinner creation device IDs -- a host creating dinners on the same device
    # as another host is a stronger cluster signal than guest RSVP overlap alone.
    # Same high-volume and cross-dinner filters apply (via cross_dinner_fps).
    case_fps = {}
    for cid in scored_cases:
        camp = campaigns[cid]
        fps = set()
        host = camp['host']
        if host:
            fp = host.get('RSVP Device Fingerprint ID', '')
            if fp: fps.add(fp)
        # Include dinner creation device ID
        creation_device = camp.get('dinner_created_device_id', '') or (
            host.get('Dinner Created Device ID', '') if host else '')
        if creation_device and creation_device not in ('nan', 'None', ''):
            fps.add(creation_device)
        # Include profile creation device ID -- strongest signal
        profile_device = host.get('Profile Created Device ID', '') if host else ''
        if profile_device and profile_device not in ('nan', 'None', ''):
            fps.add(profile_device)
        for g in camp['guests']:
            fp = g.get('RSVP Device Fingerprint ID', '')
            if fp: fps.add(fp)
        case_fps[cid] = fps

    # Find groups sharing a cross-dinner FP
    shared_fp_groups = collections.defaultdict(set)
    for cid, fps in case_fps.items():
        for fp in fps:
            if fp in cross_dinner_fps:
                shared_fp_groups[fp].add(cid)

    # Cluster = 2+ scored cases sharing a FP
    clusters = []
    seen = set()
    for fp, group in sorted(shared_fp_groups.items(), key=lambda x: -len(x[1])):
        if len(group) < 2:
            continue
        new_members = group - seen
        if len(new_members) < 2:
            continue

        # Cross-dinner PID sequentiality check
        # Collect all profiled guest PIDs across all cluster member dinners
        all_pids = []
        for cid in new_members:
            for g in campaigns[cid]['guests']:
                try:
                    pid = int(g.get('Platform Profile ID', ''))
                    all_pids.append(pid)
                except (ValueError, TypeError):
                    pass
        cross_dinner_pid_sequential = False
        pid_range_note = None
        if len(all_pids) >= 3:
            all_pids_sorted = sorted(all_pids)
            pid_range = all_pids_sorted[-1] - all_pids_sorted[0]
            # Sequential across dinners if range is small relative to count
            if pid_range <= len(all_pids) * 3:
                cross_dinner_pid_sequential = True
                pid_range_note = f"Cross-dinner PIDs sequential: {all_pids_sorted[0]}–{all_pids_sorted[-1]} (range {pid_range} across {len(all_pids)} guests)"

        clusters.append({
            'fp': fp,
            'members': sorted(new_members),
            'cross_dinner_pid_sequential': cross_dinner_pid_sequential,
            'pid_range_note': pid_range_note,
        })
        seen.update(new_members)

    return clusters


def lead_bounce_candidates(campaigns):
    """Lead guests (plus-ones) with a blank bounce field at dinners where treating them as bounced could move the bounce share across
    50% or 75%. Their Contact records need a bounce lookup before the dinner is scored. Returns a sorted list of lowercased emails."""
    out = set()
    for c in campaigns.values():
        gs = c.get('guests', [])
        n = len(gs)
        if n < 3:
            continue
        bounced = [g for g in gs if (g.get('Mandrill Bounce Reason') or '').strip()]
        unknown = [g for g in gs if g.get('is_lead') and not (g.get('Mandrill Bounce Reason') or '').strip()]
        if not unknown:
            continue
        cur, pot = len(bounced) / n, (len(bounced) + len(unknown)) / n
        if cur <= 0.5 < pot or cur < 0.75 <= pot:
            out |= {(g.get('Email') or g.get('Campaign Member Email') or '').strip().lower() for g in unknown}
    return sorted(e for e in out if e)


def compute_outside_scope_links(all_campaigns, scope_campaigns, all_fps, high_volume, scored_cids, cross_dinner=None):
    """For each flagged (scored) dinner, the OTHER hosts' dinners that are not in the review but share one of its devices: either they
    scored 0, or they are outside this run's scope (Wednesday: not Planned with Guest Count Met). Never scored; listed for staff.
    A device counts only when it is one of the host's own devices, or 2+ of this dinner's guests used it, because a single guest
    attending two dinners is normal. Devices on 8+ dinners are shared infrastructure and skipped. The same host's other dinners are skipped."""
    bad = ('', 'nan', 'None')
    scored = set(scored_cids)
    links = {}
    _oneoff_cache = {}

    def _one_off(other):
        # The linked dinner's OWN score (2026-10-28, Pammie): a connected host with their own bad guest evidence must not stay invisible
        # just because the dinner is outside this run's scope. Context for staff, never an automatic case.
        if other in _oneoff_cache:
            return _oneoff_cache[other]
        res = {'one_off_score': None, 'one_off_tier': None, 'one_off_signals': []}
        oc = all_campaigns.get(other) or {}
        if cross_dinner is not None and len(oc.get('guests', [])) >= 3:
            try:
                sc = score_campaign(other, oc, cross_dinner, high_volume, campaigns=all_campaigns)
                total = sum(v.get('score_contribution', 0) for v in sc.values())
                res = {'one_off_score': total, 'one_off_tier': tier_from_score(total),
                       'one_off_signals': [v['name'] for v in sorted(sc.values(), key=lambda x: -x.get('score_contribution', 0))
                                           if v.get('score_contribution', 0) > 0][:3]}
            except Exception:
                pass
        _oneoff_cache[other] = res
        return res

    for cid in scored_cids:
        camp = all_campaigns.get(cid) or {}
        host = camp.get('host') or {}
        host_devs = set()
        for k in ('RSVP Device Fingerprint ID', 'Dinner Created Device ID', 'Profile Created Device ID'):
            d = host.get(k, '')
            if d and d not in bad:
                host_devs.add(d)
        d = camp.get('dinner_created_device_id', '')
        if d and d not in bad:
            host_devs.add(d)
        guest_counts = collections.Counter(g.get('RSVP Device Fingerprint ID', '') for g in camp.get('guests', [])
                                           if g.get('RSVP Device Fingerprint ID', '') not in bad)
        devs = host_devs | {fp for fp, n in guest_counts.items() if n >= 2}
        host_id = (host.get('Contact ID') or '')[:15]
        found = {}
        for fp in sorted(devs):
            if fp in high_volume or fp not in all_fps:
                continue
            for other in all_fps[fp]:
                if other == cid or other in scored:
                    continue
                oc = all_campaigns.get(other) or {}
                oh = oc.get('host') or {}
                if host_id and (oh.get('Contact ID') or '')[:15] == host_id:
                    continue
                rec = found.setdefault(other, {
                    'campaign_id': other,
                    'host_name': ((oh.get('First Name', '') + ' ' + oh.get('Last Name', '')).strip() or 'no host row'),
                    'dinner_name': oh.get('Campaign Name', '') or oc.get('name', ''),
                    'status': oh.get('Campaign Status', ''),
                    'guest_count_met': oh.get('Guest Count Met?', ''),
                    'in_run_scope': other in scope_campaigns,
                    'via_device': [],
                })
                rec['via_device'].append(fp)
        if found:
            for rec in found.values():
                rec.update(_one_off(rec['campaign_id']))
            links[cid] = list(found.values())[:6]
    return links

HOST_CHAIN_GAP = 2        # Host Profile ID chain: neighbouring host Profile IDs no more than this far apart
HOST_CHAIN_MIN_HOSTS = 3  # a chain is 3 or more hosts


def compute_host_profile_chains(all_campaigns):
    """Host Profile ID chain (decided 2026-10-29, Pammie): hosts whose Platform Profile IDs, sorted, form a run of
    HOST_CHAIN_MIN_HOSTS or more where every gap between neighbours is HOST_CHAIN_GAP or less. Looks at every host
    in the report, flagged or not. Returns {host_id_15: {'size': n, 'max_gap': g, 'others': [names]}}.
    Never prints or stores Profile ID numbers. Scoring (partner required) is done in run()."""
    pids = {}
    for camp in all_campaigns.values():
        h = camp.get('host') or {}
        h15 = (h.get('Contact ID') or '')[:15]
        p = str(h.get('Platform Profile ID') or '').strip()
        if h15 and p.isdigit():
            nm = ((h.get('First Name', '') or '') + ' ' + (h.get('Last Name', '') or '')).strip()
            pids[int(p)] = (h15, nm)
    out = {}
    ks = sorted(pids)
    run_ = [ks[0]] if ks else []
    for a in ks[1:] + [None]:
        if a is not None and a - run_[-1] <= HOST_CHAIN_GAP:
            run_.append(a)
            continue
        if len(run_) >= HOST_CHAIN_MIN_HOSTS:
            gaps = [y - x for x, y in zip(run_, run_[1:])]
            for x in run_:
                out[pids[x][0]] = {'size': len(run_), 'max_gap': max(gaps),
                                   'others': [pids[y][1] for y in run_ if y != x]}
        run_ = [a] if a is not None else []
    return out


def creation_device_groups(all_campaigns, flagged15):
    """Dinner-creation devices used by several hosts in this week's report (2026-11-19, Pammie).
    A device qualifies at 3 to 9 hosts, or at 2 hosts when one of them is flagged. 10 or more hosts is shared infrastructure.
    Returns {device: {host id (15): name}} for qualifying devices only. A device with 20+ accounts in the last year (--device-accounts, 2026-12-16) is shared infrastructure and is left out."""
    def _nm(h):
        return ((h.get('First Name', '') or '') + ' ' + (h.get('Last Name', '') or '')).strip()
    dev = collections.defaultdict(dict)
    for camp in all_campaigns.values():
        h = camp.get('host') or {}
        h15 = (h.get('Contact ID') or '')[:15]
        fp = (camp.get('dinner_created_device_id', '') or h.get('Dinner Created Device ID', '') or '').strip()
        if h15 and fp and fp not in ('nan', 'None'):
            dev[fp][h15] = _nm(h)
    out = {}
    for fp, members in dev.items():
        n_h = len(members)
        if n_h >= CREATION_DEVICE_SHARED_AT:
            continue
        if DEVICE_ACCOUNTS.get(fp, 0) >= DEVICE_ACCOUNTS_SHARED:
            continue   # 20+ accounts in the last year is shared infrastructure, same lookup as guest devices (2026-12-16, Pammie)
        if n_h >= CREATION_DEVICE_MIN_HOSTS or (n_h >= 2 and any(i in flagged15 for i in members)):
            out[fp] = members
    return out


def compute_lookup_hosts(all_campaigns, scope_campaigns, high_volume, flagged15, gated_entries):
    """Hosts who get a read-only Pass 2 lookup: no score, no case, no referral and no longitudinal request (2026-11-04, Pammie).
    A high-confidence signal that did not score for lack of a pair still triggers a look at the host. Groups:
      new_hosts          application date within 90 days of the run date (from the report; confirm in Salesforce)
      blank_date_hosts   no application date in the report (confirm in Salesforce)
      device_hosts       3+ guests share one non-high-volume device at a dinner, or the host's own device matches a guest's
      chain_hosts        3+ hosts whose Platform Profile IDs are within 2 of each other (across every host in the report)
      gated_pid_hosts    Sequential guest Profile IDs met its threshold but did not score
      gated_bounce_hosts guest email bounces at 50 to 74% met their threshold but did not score (a pair is needed below 75%)
      creation_device_hosts  several hosts created dinners on one device in this week's report (3 to 9 hosts, or 2 when one is flagged;
                         10 or more hosts is shared infrastructure). Lookup only: a shared creation device never scores on its own (2026-11-19, Pammie).
    Hosts already flagged (score above 0) are excluded: they get the full Pass 2."""
    groups = {k: {} for k in ('new_hosts', 'blank_date_hosts', 'device_hosts', 'chain_hosts', 'gated_pid_hosts', 'gated_bounce_hosts', 'creation_device_hosts')}

    def nm(h):
        return ((h.get('First Name', '') or '') + ' ' + (h.get('Last Name', '') or '')).strip()

    devices_in_play = set(creation_device_groups(all_campaigns, flagged15))   # creation devices get the same 20+ accounts check (2026-12-16, Pammie)
    for cid, camp in scope_campaigns.items():
        h = camp.get('host')
        h15 = ((h or {}).get('Contact ID') or '')[:15]
        if h:
            _gc = collections.Counter(fp for fp in ((g.get('RSVP Device Fingerprint ID') or '').strip() for g in camp.get('guests', [])) if fp)
            _hf = {fp for fp in ((h.get(k) or '').strip() for k in ('RSVP Device Fingerprint ID', 'Dinner Created Device ID', 'Profile Created Device ID')) if fp}
            devices_in_play |= {fp for fp, n in _gc.items() if n >= 3 or fp in _hf}
        if not h or not h15 or h15 in flagged15:
            continue
        d = _report_app_date(h)
        if d is None:
            groups['blank_date_hosts'][h15] = nm(h)
        elif (REVIEW_DATE - d).days <= 90:
            groups['new_hosts'][h15] = nm(h)
        counts = collections.Counter(fp for fp in ((g.get('RSVP Device Fingerprint ID') or '').strip() for g in camp.get('guests', []))
                                     if fp and fp not in high_volume)
        host_fps = {fp for fp in ((h.get(k) or '').strip() for k in ('RSVP Device Fingerprint ID', 'Dinner Created Device ID', 'Profile Created Device ID'))
                    if fp and fp not in high_volume}
        if any(n >= 3 for n in counts.values()) or (host_fps & set(counts)):
            groups['device_hosts'][h15] = nm(h)
    pids = {}
    for camp in all_campaigns.values():
        h = camp.get('host') or {}
        h15 = (h.get('Contact ID') or '')[:15]
        p = str(h.get('Platform Profile ID') or '').strip()
        if h15 and p.isdigit() and h15 not in flagged15:
            pids[int(p)] = (h15, nm(h))
    ks = sorted(pids)
    run_ = [ks[0]] if ks else []
    for a in ks[1:] + [None]:
        if a is not None and a - run_[-1] <= 2:
            run_.append(a)
            continue
        if len(run_) >= 3:
            for x in run_:
                groups['chain_hosts'][pids[x][0]] = pids[x][1]
        run_ = [a] if a is not None else []
    # creation_device_hosts: hosts who created dinners on the same device in this week's report.
    creation_links = {}
    for fp, members in creation_device_groups(all_campaigns, flagged15).items():
        n_h = len(members)
        flagged_here = sorted(i for i in members if i in flagged15)
        for i, name in members.items():
            if i in flagged15:
                continue
            if i in creation_links and creation_links[i]['hosts_on_device'] >= n_h:
                continue
            creation_links[i] = {'hosts_on_device': n_h, 'flagged_hosts_on_device': len(flagged_here), 'device': fp[:8],
                                 'other_hosts': sorted(v for k, v in members.items() if k != i)[:8]}
            groups['creation_device_hosts'][i] = name
    for e in gated_entries:
        if not e.get('host_id_15') or e['host_id_15'] in flagged15:
            continue
        if any('Sequential guest Profile IDs' in sg for sg in e.get('signals', [])):
            groups['gated_pid_hosts'][e['host_id_15']] = e.get('host', '')
        if any('Guest email bounces (50-74%)' in sg for sg in e.get('signals', [])):
            groups['gated_bounce_hosts'][e['host_id_15']] = e.get('host', '')
    reasons = collections.defaultdict(list)
    names = {}
    for g, members in groups.items():
        for i, n in members.items():
            reasons[i].append(g)
            names[i] = n
    history_ids = sorted(set(groups['device_hosts']) | set(groups['gated_pid_hosts']) | set(groups['gated_bounce_hosts']) | set(groups['creation_device_hosts']))
    return {'history_ids': history_ids, 'device_ids': sorted(devices_in_play),
            'groups': {g: sorted(m.values()) for g, m in groups.items()},
            'counts': {g: len(m) for g, m in groups.items()},
            'union_ids': sorted(reasons), 'reasons': dict(reasons), 'names': names, 'creation_device_links': creation_links}


def run(csv_path, lead_path=None, wednesday_mode=False):
    print(f"[T&S] Parsing {csv_path}...", file=sys.stderr)
    if lead_path:
        print(f"[T&S] Also merging Lead report: {lead_path}...", file=sys.stderr)
    campaigns, total_rows = parse_csv(csv_path, lead_path)
    print(f"[T&S] {total_rows} rows, {len(campaigns)} campaigns", file=sys.stderr)

    # Campaigns with guest rows but no Host row cannot be scored. Surface them for a manual look
    # instead of dropping them silently (this crashed Wednesday mode on 2026-10-14).
    no_host_cids = sorted(cid for cid, camp in campaigns.items() if not camp.get('host') and camp.get('guests'))

    # Device and IP maps use EVERY dinner in the report (2026-10-22, Pammie): only the scoring is limited to the Wednesday scope,
    # so a flagged dinner's links to dinners that are not ready yet are not lost.
    all_campaigns = campaigns

    if wednesday_mode:
        # Wednesday mode: score campaigns that are Planned with Guest Count Met? = true,
        # OR already sent (Nourishment processing may have started).
        # Sent dinners are included so they surface as flagged but are excluded from
        # the preemptive Not Approved move (nourishment_sent flag handles this).
        SENT_STATUSES = {
            'sent nourishment',
            'sent nourishment, confirmation email sent',
            'partial nourishment sent',
        }
        before = len(campaigns)
        campaigns = {
            cid: camp for cid, camp in campaigns.items()
            if (
                str((camp.get('host') or {}).get('Campaign Status', '') or '').strip().lower() == 'planned'
                and str((camp.get('host') or {}).get('Guest Count Met?', '') or '').strip().lower() in ('true', '1')
            ) or (
                str((camp.get('host') or {}).get('Campaign Status', '') or '').strip().lower() in SENT_STATUSES
            )
        }
        print(f"[T&S] Wednesday filter: {len(campaigns)} eligible campaigns (Planned+GuestCountMet or already Sent) of {before} total", file=sys.stderr)

    # ── FIELD POPULATION HEALTH CHECK ────────────────────────────────────────
    # Alert immediately if key scoring fields are unexpectedly empty
    # These fields are critical -- if they drop to near-zero something is broken in the data pipeline
    all_guest_rows = []
    for camp in campaigns.values():
        all_guest_rows.extend(camp.get('guests', []))

    total_guests = len(all_guest_rows)
    alerts = []
    if total_guests > 0:
        # Read after the Device ID / IP Address Reservation fallback (2026-11-04): recent reports leave the RSVP columns empty on purpose
        CRITICAL_FIELDS = {
            'RSVP Device Fingerprint ID': 'The device signals (Shared device fingerprint, host and guest; Same device fingerprint across guests; Cross-dinner device fingerprint match) will not score',
            'RSVP IP': 'Same IP across guests will not score',
            'Platform Profile ID': 'Sequential guest Profile IDs will not score',
        }
        alerts = []
        for field, impact in CRITICAL_FIELDS.items():
            populated = sum(1 for g in all_guest_rows if g.get(field, '').strip() not in ('', 'nan', 'None'))
            pct = populated / total_guests
            if pct < 0.05:  # Less than 5% populated = critical alert
                alerts.append(f"⚠ CRITICAL: '{field}' (after the Device ID and IP Address Reservation fallback) is {pct:.0%} populated ({populated}/{total_guests} guests). {impact}.")
            elif pct < 0.20:  # Less than 20% = warning
                alerts.append(f"⚠ WARNING: '{field}' is only {pct:.0%} populated ({populated}/{total_guests} guests). Signals may be underscoring.")

        # Mandrill bounce pipeline check: bounce data is expected to be sparse (most guests have real emails)
        # but a very low bounce rate may indicate the Mandrill sync isn't working.
        # Flag if fewer than 2% of guests have any bounce data -- suggests a pipeline issue, not normal sparsity.
        bounced_guests = [g for g in all_guest_rows if g.get('Mandrill Bounce Time/Date', '').strip() not in ('', 'nan', 'None')]
        bounce_rate = len(bounced_guests) / total_guests if total_guests > 0 else 0
        if bounce_rate < 0.02:
            alerts.append(f"⚠ WARNING: Only {len(bounced_guests)}/{total_guests} guests ({bounce_rate:.1%}) have Mandrill bounce data. This may indicate a Mandrill sync issue -- bounce signals may be underscoring.")

        if alerts:
            print("[T&S] DATA PIPELINE ALERTS:", file=sys.stderr)
            for alert in alerts:
                print(f"[T&S] {alert}", file=sys.stderr)
        else:
            print(f"[T&S] Field health check: all key fields populated", file=sys.stderr)

    # Store alerts for inclusion in JSON output
    field_alerts = alerts if total_guests > 0 else []
    if not DNN_REASON_SEEN['column']:
        field_alerts.append("⚠ WARNING: no DNN Reason column in the report. Graduated hosts cannot be told apart from Trust & Safety DNN hosts and may appear in the DNN hosts section.")
    else:
        _grad = sum(1 for c in campaigns.values() if c.get('_dnn_graduated'))
        if _grad:
            print(f"[T&S] {_grad} Graduated DNN host dinner(s) scored as regular hosts, not listed in the DNN hosts section", file=sys.stderr)
    if no_host_cids:
        msg = (f"⚠ WARNING: {len(no_host_cids)} dinner(s) have guests but no Host row in the report and were not scored. "
               f"Review manually: {', '.join(no_host_cids)}.")
        field_alerts.append(msg)
        print(f"[T&S] {msg}", file=sys.stderr)

    high_volume, cross_dinner, all_cross, all_fps = build_fp_maps(all_campaigns)
    print(f"[T&S] High-volume FPs (20+, not scored): {len(high_volume)}", file=sys.stderr)
    print(f"[T&S] Cross-dinner FPs (2-9): {len(cross_dinner)}", file=sys.stderr)

    # ── Pass 1A: Cross-host checks ────────────────────────────────────────────
    # These checks compare hosts against each other -- invisible within a single dinner.

    # 1. Cross-host shared exact IP
    # Flag any IP appearing on 2+ dinners from different hosts this week.
    # Uses dinner creation IP (Campaign) and guest RSVP IP (CampaignMember).
    cross_host_ips = collections.defaultdict(list)  # ip -> [cid]
    for cid, camp in campaigns.items():
        host = camp['host']
        if not host:
            continue
        # Dinner creation IP
        dinner_ip = (host.get('Dinner Created IP', '') or '').strip()
        if dinner_ip and dinner_ip not in ('nan', 'None', ''):
            cross_host_ips[dinner_ip].append(cid)
        # Guest RSVP IPs
        for g in camp['guests']:
            guest_ip = (g.get('RSVP IP', '') or '').strip()
            if guest_ip and guest_ip not in ('nan', 'None', ''):
                if cid not in cross_host_ips[guest_ip]:
                    cross_host_ips[guest_ip].append(cid)
    # Keep only IPs appearing on 2+ different campaigns
    cross_host_ips = {ip: list(set(cids)) for ip, cids in cross_host_ips.items()
                      if len(set(cids)) >= 2}
    # Filter out high-volume IPs (likely NAT/shared infrastructure -- threshold 10+ campaigns)
    cross_host_ips = {ip: cids for ip, cids in cross_host_ips.items()
                      if len(cids) < 10}
    print(f"[T&S] Cross-host shared IPs: {len(cross_host_ips)}", file=sys.stderr)

    # Cross-host PID batch detection is handled in Pass 2 by the agent on confirmed clusters.
    # Single-week population-level PID batches have too high a false-positive rate to be
    # useful in Pass 1. The agent checks PIDs across cluster members after cluster confirmation.
    cross_host_pid_batches = []
    print(f"[T&S] Cross-host PID check: deferred to Pass 2 (agent-executed on confirmed clusters)", file=sys.stderr)
    all_scored = {}  # cid -> {score, scored_signals, host_data}
    below_threshold_list = []   # hosts at score 0 whose guest integrity signals fired but were gated (2026-10-29)
    for cid, camp in campaigns.items():
        if not camp['host']:
            continue
        scored_signals = score_campaign(cid, camp, cross_dinner, high_volume, campaigns=all_campaigns)
        score = compute_total_score(scored_signals)
        tier = tier_from_score(score)
        if score == 0:
            _gated = [v['name'] for k, v in scored_signals.items()
                      if k in FAKE_GUEST_SIGNALS and v.get('threshold_met') and not v.get('score_contribution')]
            _small = 0 < len(camp.get('guests', [])) < MIN_GUESTS_FOR_BOUNCE and any((g.get('Mandrill Bounce Reason') or '').strip() for g in camp.get('guests', []))
            if _small:
                _gated = _gated + ['Guest email bounces on a dinner with fewer than 3 guests (not scored)']
            if _gated:
                _h = camp['host']
                below_threshold_list.append({'host_id_15': (_h.get('Contact ID') or '')[:15], 'host': ((_h.get('First Name', '') + ' ' + _h.get('Last Name', '')).strip()),
                                             'dinner': camp.get('name', ''), 'guests': len(camp.get('guests', [])),
                                             'signals': _gated, 'campaign_id': cid})

        # Also auto-include suspended/DNN
        host = camp['host']
        suspended = host.get('Suspended Flag', '') in ('1', '1.0')
        dnn = host.get('Do Not Nourish', '') in ('1', '1.0')

        if tier or suspended or dnn:
            all_scored[cid] = {
                'score': score,
                'tier': tier or 'watch',
                'scored_signals': scored_signals,
                'suspended': suspended,
                'dnn': dnn,
            }

    sus_cases = {c: d for c, d in all_scored.items() if d['score'] >= 18}
    pause_cases = {c: d for c, d in all_scored.items() if 9 <= d['score'] < 18}
    warn_cases = {c: d for c, d in all_scored.items() if 1 <= d['score'] < 9}

    print(f"[T&S] Suspension: {len(sus_cases)} | Nourishment Pause: {len(pause_cases)} | Warning: {len(warn_cases)}", file=sys.stderr)

    # ── Pass 2: Salesforce queries ───────────────────────────────────────────
    # This section is called by the agent after Pass 1.
    # The script outputs the scored data; the agent runs SF queries and merges.
    # For now, output the scored data with sf_data=None (pending SF query).
    # The agent will call run_pass2(all_scored, campaigns) after querying SF.

    # Detect clusters -- from device fingerprints, cross-host IPs, and PID batches
    clusters = detect_clusters(all_scored, campaigns, cross_dinner)
    print(f"[T&S] Clusters identified: {len(clusters)}", file=sys.stderr)

    # Build set of all member pairs already covered by device FP clusters
    fp_cluster_pairs = set()
    for cl in clusters:
        mems = cl['members']
        for i in range(len(mems)):
            for j in range(i+1, len(mems)):
                fp_cluster_pairs.add(frozenset([mems[i], mems[j]]))

    # Also flag hosts sharing a cross-host IP as a softer cluster signal
    # IP-only clusters require corroboration: at least one member must have a non-IP
    # scored signal (bounce, device FP, sequential PIDs), or both must be Nourishment Pause+.
    # IP alone is not sufficient to form a cluster case.
    NON_IP_SIGNALS = {'Guest email bounces (75%+)', 'Guest email bounces (50-74%)',
                      'Same device fingerprint across guests', 'Cross-dinner device fingerprint match',
                      'Sequential guest Profile IDs (100%)', 'Sequential guest Profile IDs (55-99%)'}

    for ip, cids in cross_host_ips.items():
        scored_members = [cid for cid in cids if cid in all_scored]
        if len(scored_members) < 2:
            continue
        # Check if every pair is already covered by a device FP cluster
        all_pairs_covered = all(
            frozenset([scored_members[i], scored_members[j]]) in fp_cluster_pairs
            for i in range(len(scored_members))
            for j in range(i+1, len(scored_members))
        )
        if all_pairs_covered:
            continue
        # Require at least one member to have a non-IP corroborating signal
        has_corroboration = False
        for cid in scored_members:
            d = all_scored.get(cid, {})
            member_signals = {v['name'] for v in d.get('scored_signals', {}).values()
                              if v.get('score_contribution', 0) > 0}
            if member_signals & NON_IP_SIGNALS:
                has_corroboration = True
                break
        if not has_corroboration:
            continue
        clusters.append({
            'fp': None,
            'members': scored_members,
            'cross_dinner_pid_sequential': False,
            'pid_range_note': None,
            'shared_ip_note': f"Shared IP {ip} across {len(cids)} dinners this week",
        })

    # Merge overlapping IP-only clusters into single clusters using union-find
    # Also: if an IP cluster overlaps with an FP cluster, add new members to the FP cluster
    # rather than creating a separate entry.
    ip_clusters_raw = [cl for cl in clusters if not cl.get('fp')]
    fp_clusters = [cl for cl in clusters if cl.get('fp')]

    # For each IP cluster, check if its members overlap with an FP cluster
    # IP-adjacent hosts (connected via IP only to a device FP cluster member) are NOT added
    # as full cluster members -- they surface as individual cases with a connection note instead.
    # They need their own scored signals to appear at all; IP alone is not sufficient.
    for ip_cl in ip_clusters_raw:
        ip_members = set(ip_cl['members'])
        for fp_cl in fp_clusters:
            fp_members = set(fp_cl['members'])
            overlap = ip_members & fp_members
            if overlap:
                new_members = ip_members - fp_members
                if new_members:
                    # Don't add to cluster -- track as ip_adjacent on the FP cluster for reference
                    fp_cl.setdefault('ip_adjacent', {})
                    for cid in new_members:
                        fp_cl['ip_adjacent'][cid] = ip_cl.get('shared_ip_note', 'shared IP')
                ip_cl['_merged_into_fp'] = True
                break

    # Keep only IP clusters that weren't merged into an FP cluster
    ip_clusters_remaining = [cl for cl in ip_clusters_raw if not cl.get('_merged_into_fp')]

    if ip_clusters_remaining:
        # Union-find to merge overlapping IP clusters
        parent = {}
        def find(x):
            parent.setdefault(x, x)
            if parent[x] != x: parent[x] = find(parent[x])
            return parent[x]
        def union(x, y):
            parent[find(x)] = find(y)

        ip_notes = {}
        for cl in ip_clusters_remaining:
            mems = cl['members']
            note = cl.get('shared_ip_note', '')
            for m in mems: find(m)
            for i in range(len(mems)): union(mems[0], mems[i])
            root = find(mems[0])
            ip_notes.setdefault(root, []).append(note)

        merged = {}
        for cl in ip_clusters_remaining:
            root = find(cl['members'][0])
            if root not in merged:
                merged[root] = {'members': set(), 'notes': ip_notes.get(root, [])}
            merged[root]['members'].update(cl['members'])

        ip_clusters_final = [
            {
                'fp': None,
                'members': sorted(v['members']),
                'cross_dinner_pid_sequential': False,
                'pid_range_note': None,
                'shared_ip_note': '; '.join(dict.fromkeys(v['notes'])),
            }
            for v in merged.values()
            if len(v['members']) >= 2
        ]
    else:
        ip_clusters_final = []

    clusters = fp_clusters + ip_clusters_final
    print(f"[T&S] Clusters after merge: {len(clusters)}", file=sys.stderr)
    # Only device FP clusters elevate tier -- IP-only clusters don't appear in UI
    # and should not override individual tier
    cluster_cids = set()
    for cl in clusters:
        if cl.get('fp'):  # device FP clusters only
            cluster_cids.update(cl['members'])

    # Apply cluster rule: any host in a cluster gets Nourishment Pause minimum
    # Suspension still requires score 18+ -- cluster membership alone is not sufficient
    # for the more serious consequence tier and email language
    for cid in cluster_cids:
        if cid in all_scored and all_scored[cid]['tier'] == 'warning':
            all_scored[cid]['tier'] = 'warning_dnn'
            all_scored[cid]['_cluster_override'] = True

    # NuRoots standing rule: any dinner created on, or with guests from, a known NuRoots device
    # is automatic Suspension regardless of score, even on a first offense. Applied in the script
    # so the agent never has to override the script's tier.
    for cid, camp in campaigns.items():
        host = camp.get('host')
        if not host:
            continue
        fps = [camp.get('dinner_created_device_id', ''), host.get('Dinner Created Device ID', ''),
               host.get('Profile Created Device ID', ''), host.get('RSVP Device Fingerprint ID', '')]
        fps += [g.get('RSVP Device Fingerprint ID', '') for g in camp.get('guests', [])]
        hit = next((nuroots_match(f) for f in fps if nuroots_match(f)), None)
        if not hit:
            continue
        if cid not in all_scored:
            all_scored[cid] = {
                'score': 0,
                'tier': 'suspension',
                'scored_signals': score_campaign(cid, camp, cross_dinner, high_volume, campaigns=all_campaigns),
                'suspended': host.get('Suspended Flag', '') in ('1', '1.0'),
                'dnn': host.get('Do Not Nourish', '') in ('1', '1.0'),
            }
        all_scored[cid]['tier'] = 'suspension'
        all_scored[cid]['_nuroots_match'] = hit
        print(f"[T&S] NuRoots device match on {cid} ({hit[:8]}...): tier set to Suspension", file=sys.stderr)

    # Remove existing cases (suspended + active status) from scored output
    existing_case_cids = {cid for cid, camp in campaigns.items() if camp.get('_existing_case')}
    all_scored = {cid: d for cid, d in all_scored.items() if cid not in existing_case_cids}

    # Same-address cross-host flags
    addresses = collections.defaultdict(list)
    for cid, camp in campaigns.items():
        addr = normalize_address(camp.get('address', ''))
        host = camp['host']
        if addr and host:
            eligible_raw = host.get('Total Eligible Nourishment', '')
            try:
                eligible_str = f"${float(eligible_raw):,.0f}" if eligible_raw else '—'
            except:
                eligible_str = eligible_raw or '—'
            addresses[addr].append({
                'cid': cid,
                'contact_id': host.get('Contact ID', ''),
                'name': (host.get('First Name', '') + ' ' + host.get('Last Name', '')).strip(),
                'address': camp.get('address', ''),
                'dinner_name': camp.get('name', ''),
                'description': camp.get('description', '') or '',
                'eligible': eligible_str,
            })
    same_address = {addr: hosts for addr, hosts in addresses.items() if len(hosts) >= 2}

    # Inject sig_addr into scored_signals for hosts sharing an address with another host this week.
    # Corroborating only -- needs at least one other signal to score.
    # Build a lookup: cid -> list of other host names at same address
    addr_cid_to_others = {}
    for addr, hosts in same_address.items():
        cids = [h['cid'] for h in hosts]
        names = [h['name'] for h in hosts]
        for h in hosts:
            others = [n for n in names if n != h['name']]
            addr_cid_to_others[h['cid']] = {'addr': addr, 'others': others}

    for cid, d in all_scored.items():
        if cid not in addr_cid_to_others:
            continue
        info = addr_cid_to_others[cid]
        others_str = ', '.join(info['others'])
        # Add sig_addr to scored_signals -- only scores if paired with another signal
        companions = {k for k, v in d['scored_signals'].items() if v['threshold_met'] and k != 'sig_addr'}
        met = bool(companions)
        d['scored_signals']['sig_addr'] = {
            'sig_key': 'sig_addr',
            'name': SIG_NAMES['sig_addr'],
            'weight': SIGNAL_WEIGHTS['sig_addr'],
            'desc': f"Shares address ({info['addr']}) with: {others_str}",
            'observed': f"{others_str}",
            'threshold': 'Any (needs pairing)',
            'threshold_met': True,
            'score_contribution': SIGNAL_WEIGHTS['sig_addr'] if met else 0,
            'triggered': met,
        }
        if met:
            d['score'] += SIGNAL_WEIGHTS['sig_addr']
            if not d.get('_nuroots_match'):
                d['tier'] = tier_from_score(d['score'])

    # Host Profile ID chain (decided 2026-10-29, built 2026-11-06, Pammie): 3 or more hosts whose Profile IDs are within 2 of
    # each other. Weight 3, and a partner is required: the host must already have another signal that actually scores
    # (a signal that was gated to 0 does not count, so a device-only or address-only host does not become a case).
    # Hosts in a chain with no partner stay in the lookup-only group, as before.
    host_chains = compute_host_profile_chains(all_campaigns)
    for cid, d in all_scored.items():
        _h = campaigns[cid].get('host') or {}
        _h15 = (_h.get('Contact ID') or '')[:15]
        info = host_chains.get(_h15)
        if not info:
            continue
        partners = [k for k, v in d['scored_signals'].items() if k != 'sig_chain' and v.get('score_contribution', 0) > 0]
        met = bool(partners)
        others = info['others']
        others_str = ', '.join(others[:5]) + (f" and {len(others) - 5} more" if len(others) > 5 else '')
        d['scored_signals']['sig_chain'] = {
            'sig_key': 'sig_chain',
            'name': SIG_NAMES['sig_chain'],
            'weight': SIGNAL_WEIGHTS['sig_chain'],
            'desc': f"Host Profile IDs form a chain of {info['size']} hosts, every gap between neighbours {info['max_gap']} or less (with {others_str}). Gap of {HOST_CHAIN_GAP} or less, 3 or more hosts, needs a partner signal.",
            'observed': f"chain of {info['size']} hosts, largest gap {info['max_gap']}",
            'threshold': '3+ hosts, gaps of 2 or less (needs a partner)',
            'threshold_met': True,
            'score_contribution': SIGNAL_WEIGHTS['sig_chain'] if met else 0,
            'triggered': met,
        }
        if met:
            d['score'] += SIGNAL_WEIGHTS['sig_chain']
            if not d.get('_nuroots_match'):
                d['tier'] = tier_from_score(d['score'])

    # Dinner-creation device shared across hosts (decided 2026-11-19, Pammie). Weight 3. A partner is required: the host must already
    # have another signal that actually scores (a signal gated to 0 does not count, and Same dinner address does not count), so a
    # shared device alone never makes a case. Corroborating, never high confidence. Hosts with no partner stay lookup-only.
    # The host's own device is counted once: skipped when Shared device fingerprint, host and guest already scored on it.
    _flagged_now = {((campaigns[c].get('host') or {}).get('Contact ID') or '')[:15] for c, d in all_scored.items() if d['score'] > 0}
    _cdev_groups = creation_device_groups(all_campaigns, _flagged_now)
    for cid, d in all_scored.items():
        _camp = campaigns[cid]
        _h = _camp.get('host') or {}
        _h15 = (_h.get('Contact ID') or '')[:15]
        _fp = (_camp.get('dinner_created_device_id', '') or _h.get('Dinner Created Device ID', '') or '').strip()
        _members = _cdev_groups.get(_fp)
        if not _members or _h15 not in _members:
            continue
        _guest_fps = {(g.get('RSVP Device Fingerprint ID') or '').strip() for g in _camp.get('guests', [])}
        if _fp in _guest_fps and d['scored_signals'].get('sig1', {}).get('score_contribution', 0) > 0:
            continue
        _partners = [k for k, v in d['scored_signals'].items() if k not in ('sig_cdev', 'sig_addr') and v.get('score_contribution', 0) > 0]
        _met = bool(_partners)
        _others = sorted(v for k, v in _members.items() if k != _h15)
        _others_str = ', '.join(_others[:5]) + (f" and {len(_others) - 5} more" if len(_others) > 5 else '')
        d['scored_signals']['sig_cdev'] = {
            'sig_key': 'sig_cdev',
            'name': SIG_NAMES['sig_cdev'],
            'weight': SIGNAL_WEIGHTS['sig_cdev'],
            'desc': f"{len(_members)} hosts created dinners on one device in this week's report (with {_others_str}). 3 to 9 hosts, or 2 when one is flagged; needs a partner signal.",
            'observed': f"{len(_members)} hosts on one creation device this week",
            'threshold': '3 to 9 hosts (or 2 with a flagged host), needs a partner',
            'threshold_met': True,
            'score_contribution': SIGNAL_WEIGHTS['sig_cdev'] if _met else 0,
            'triggered': _met,
        }
        if _met:
            d['score'] += SIGNAL_WEIGHTS['sig_cdev']
            if not d.get('_nuroots_match'):
                d['tier'] = tier_from_score(d['score'])

    # Tier tally after the cross-host signals (the first tally runs before sig_addr, sig_chain and sig_cdev add points)
    _s2 = {c: d for c, d in all_scored.items() if d['score'] >= 18}
    _p2 = {c: d for c, d in all_scored.items() if 9 <= d['score'] < 18}
    _w2 = {c: d for c, d in all_scored.items() if 1 <= d['score'] < 9}
    if (len(_s2), len(_p2), len(_w2)) != (len(sus_cases), len(pause_cases), len(warn_cases)):
        print(f"[T&S] Tier tally after cross-host signals: Suspension: {len(_s2)} | Nourishment Pause: {len(_p2)} | Warning: {len(_w2)}", file=sys.stderr)
    sus_cases, pause_cases, warn_cases = _s2, _p2, _w2

    # Save intermediate for agent to use
    output = {
        'campaigns': {cid: {
            'score': d['score'],
            'tier': d['tier'],
            'nuroots_match': d.get('_nuroots_match'),
            'suspended': d['suspended'],
            'dnn': d['dnn'],
            'host_id_15': campaigns[cid]['host'].get('Contact ID', '') if campaigns[cid]['host'] else '',
            'host_name': (campaigns[cid]['host'].get('First Name','') + ' ' + campaigns[cid]['host'].get('Last Name','')).strip() if campaigns[cid]['host'] else '',
            'dinner_name': campaigns[cid].get('name',''),
            'address': campaigns[cid].get('address',''),
            'eligible': campaigns[cid]['host'].get('Total Eligible Nourishment','') if campaigns[cid]['host'] else '',
            'guest_count': len(campaigns[cid]['guests']),
            'signals': {k: {
                'name': v['name'],
                'triggered': v['triggered'],
                'weight': v['weight'],
                'observed': v.get('observed',''),
                'threshold': v['threshold'],
                'threshold_met': v['threshold_met'],
                'score_contribution': v['score_contribution'],
            } for k, v in d['scored_signals'].items()},
            'score_breakdown': build_score_breakdown(d['scored_signals'], d['score']),
        } for cid, d in all_scored.items()},
        'clusters': clusters,
        'same_address': {addr: hosts for addr, hosts in same_address.items()},
        'cross_host_ips': cross_host_ips,
        'cross_host_pid_batches': cross_host_pid_batches,
        'high_volume_fps': {fp: len(all_fps[fp]) for fp in high_volume},
        'outside_scope_links': compute_outside_scope_links(all_campaigns, campaigns, all_fps, high_volume, list(all_scored.keys()), cross_dinner),
        'lead_bounce_candidates': lead_bounce_candidates(campaigns),
        'below_threshold': below_threshold_list,
        'lookup_hosts': compute_lookup_hosts(all_campaigns, campaigns, high_volume,
                                             {((campaigns[c]['host'] or {}).get('Contact ID') or '')[:15] for c in all_scored},
                                             below_threshold_list),
        'total_dinners': len(campaigns),
        'field_alerts': field_alerts,
        'summary': {
            'suspension': len(sus_cases),
            'warning_dnn': len(pause_cases),
            'warning': len(warn_cases),
            'clusters': len(clusters),
        }
    }

    fname = _out(f'ts_pass1_{REVIEW_DATE.strftime("%Y%m%d")}.json')
    with open(fname, 'w') as f:
        json.dump(output, f, indent=2)
    print(f"[T&S] Pass 1 results saved to {fname}", file=sys.stderr)
    return output


def normalize_address(addr):
    """
    Normalize address for same-address grouping.
    - Street address (starts with number): match on street + zip
    - Venue/city-only entry (no street number): match on city + zip
      These catch retreat centers, camps, and shared venues.
    """
    if not addr:
        return ''
    addr = re.sub(r',?\s*USA$', '', addr.strip(), flags=re.IGNORECASE)
    addr = re.sub(r',?\s*États-Unis$', '', addr, flags=re.IGNORECASE)
    parts = [p.strip() for p in addr.split(',')]
    has_street = bool(re.match(r'^\d+', parts[0])) if parts else False
    if has_street and len(parts) >= 2:
        street = parts[0].lower()
        zip_match = re.search(r'\d{5}', parts[-1])
        zip_code = zip_match.group() if zip_match else parts[-1].strip().lower()
        return f"{street} {zip_code}"
    elif len(parts) >= 2:
        city = parts[-2].strip().lower()
        state_zip = parts[-1].strip().lower()
        # Skip bare city matches for large metros -- too coarse to be meaningful
        LARGE_CITIES = {'new york', 'brooklyn', 'manhattan', 'los angeles', 'chicago',
                        'houston', 'philadelphia', 'phoenix', 'san antonio', 'san diego',
                        'dallas', 'san jose', 'austin', 'jacksonville', 'san francisco',
                        'columbus', 'charlotte', 'indianapolis', 'seattle', 'denver',
                        'boston', 'miami', 'atlanta', 'washington', 'nashville',
                        'portland', 'las vegas', 'memphis', 'baltimore', 'milwaukee'}
        if city in LARGE_CITIES:
            return ''
        return f"cityzip:{city} {state_zip}"
    return addr.lower()


DEVICE_SIGNAL_KEYS = ('sig1', 'sig2', 'sig3', 'sig_cdev')

def case_device_links(cid, campaigns, signal_keys):
    """Full device IDs behind a case's device signals, each with the backend device activity link (2026-12-17, Pammie).
    Covers the dinner-creation device too. Devices with 20+ accounts in the last year are shared infrastructure and are left out
    only when the check has been run, so a card never lists a device the score ignored. Returns [] when the case has no device signal."""
    if not any(k in (signal_keys or ()) for k in DEVICE_SIGNAL_KEYS):
        return []
    camp = campaigns.get(cid) or {}
    host = camp.get('host') or {}
    def _clean(v):
        v = str(v or '').strip()
        return v if len(v) > 8 and v.lower() not in ('nan', 'none') else ''
    found = collections.OrderedDict()   # fingerprint -> role
    def _add(fp, role):
        if fp and DEVICE_ACCOUNTS.get(fp, 0) < DEVICE_ACCOUNTS_SHARED and fp not in found:
            found[fp] = role
    guest_counts = collections.Counter(_clean(g.get('RSVP Device Fingerprint ID')) for g in camp.get('guests', []) if (g.get('Member Status', '') or '').lower() != 'host')
    guest_counts.pop('', None)
    host_fps = {fp for fp in (_clean(host.get(k)) for k in ('RSVP Device Fingerprint ID', 'Dinner Created Device ID', 'Profile Created Device ID')) if fp}
    if 'sig_cdev' in signal_keys:
        for k, role in (('Dinner Created Device ID', 'Dinner creation device (host)'), ('Profile Created Device ID', 'Profile creation device (host)')):
            fp = _clean(host.get(k))
            if not fp:
                continue
            others = {c2 for c2, cp in campaigns.items() if c2 != cid and any(_clean((cp.get('host') or {}).get(k2)) == fp for k2 in ('Dinner Created Device ID', 'Profile Created Device ID'))}
            if others:
                _add(fp, role)
    if 'sig1' in signal_keys:
        for fp in guest_counts:
            if fp in host_fps:
                _add(fp, 'Host and guest share this device')
    if 'sig3' in signal_keys:
        for fp, n in guest_counts.most_common():
            if n >= 3:
                _add(fp, f'{n} guests RSVP\'d from this device')
    if 'sig2' in signal_keys:
        for fp in guest_counts:
            if sum(1 for c2, cp in campaigns.items() if c2 != cid and any(_clean(g.get('RSVP Device Fingerprint ID')) == fp for g in cp.get('guests', []))) >= 1:
                _add(fp, 'Guest device also seen at other dinners')
    return [{'fingerprint': fp, 'url': FP_BASE.format(fp), 'role': role, 'accounts': DEVICE_ACCOUNTS.get(fp)} for fp, role in found.items()]

def build_ts_ui_data(pass1_output, sf_results, campaigns, wednesday_mode=False):
    """
    Build final ts_ui_data JSON from Pass 1 results + Salesforce data.
    sf_results: dict of contact_id_15 -> SF Contact record
    """
    # Build shared IP partner lookup: cid -> list of (ip, partner_cids)
    # Used to note IP connections on individual case cards without creating IP cluster cases
    shared_ip_partners = {}
    for ip, cids in pass1_output.get('cross_host_ips', {}).items():
        scored_cids = [c for c in cids if c in pass1_output.get('campaigns', {})]
        if len(scored_cids) >= 2:
            for cid in scored_cids:
                partners = [c for c in scored_cids if c != cid]
                if partners:
                    shared_ip_partners.setdefault(cid, []).append((ip, partners))

    # Build ip_adjacent lookup: cid -> {cluster_name, ip_note}
    # Hosts connected to a device FP cluster via IP only -- surface as connection note on individual case
    ip_adjacent_lookup = {}
    for cluster in pass1_output.get('clusters', []):
        if not cluster.get('fp'):
            continue
        for cid, ip_note in cluster.get('ip_adjacent', {}).items():
            cluster_name = ' / '.join(
                n.split()[-1] if (n := pass1_output['campaigns'].get(m, {}).get('host_name', '')) else '?'
                for m in cluster['members']
            )
            ip_adjacent_lookup[cid] = {'cluster_name': cluster_name, 'ip_note': ip_note}
    # Build existing cases FIRST so we can exclude them from scored cases
    existing_cases = []
    for cid, camp in campaigns.items():
        if camp.get('_existing_case') and camp.get('host'):
            host = camp['host']
            contact_id = host.get('Contact ID', '')
            host_id_18 = sf_results.get(contact_id, {}).get('Id', sf_15_to_18(contact_id)) if contact_id else ''
            existing_cases.append({
                'host_name': f"{host.get('First Name','')} {host.get('Last Name','')}".strip(),
                'contact_id': contact_id,
                'sf_url': SF_BASE.format(host_id_18) if host_id_18 else '',
                'campaign_id': cid,
                'campaign_url': SF_CAMPAIGN_BASE.format(cid),
                'dinner_name': camp.get('name', ''),
                'opportunities': get_opportunities(camp),
                'campaign_status': camp.get('_suspended_status', ''),
                'nourishment_received': f"${float(host.get('Total Nourishment Received', 0) or 0):,.0f}",
                'nourishment_eligible': f"${float(host.get('Total Eligible Nourishment', 0) or 0):,.0f}",
                'note': (
                    (
                        f"Suspended host -- dinner already blocked (status: {camp.get('_suspended_status','')}). No action needed."
                        if camp.get('_suspended_status','').lower() in ['not approved','aborted','not nourishing']
                        else f"Suspended host -- Nourishment already sent (status: {camp.get('_suspended_status','')}). Suspended after nourishment ran. No action needed."
                        if 'sent nourishment' in camp.get('_suspended_status','').lower() or 'partial nourishment' in camp.get('_suspended_status','').lower()
                        else f"Suspended host with active dinner (status: {camp.get('_suspended_status','')}). Review -- new dinner may need to be blocked."
                    )
                    if camp.get('_existing_case_type') == 'suspension'
                    else (
                        f"DNN host (reason: Trust & Safety) posted a new dinner (status: {camp.get('_suspended_status','')}). Check in before approving Nourishment -- may be returning after a gap."
                        if (camp.get('_dnn_reason','') or '').lower().startswith('trust')
                        else f"DNN host (reason: {camp.get('_dnn_reason')}) posted a new dinner (status: {camp.get('_suspended_status','')}). Confirm the reason before acting."
                        if camp.get('_dnn_reason')
                        else f"DNN host posted a new dinner (status: {camp.get('_suspended_status','')}). DNN reason is blank: confirm whether it is Trust & Safety or Graduated before acting."
                    )
                ),
                'dnn_reason': camp.get('_dnn_reason', '') if camp.get('_existing_case_type') == 'dnn' else '',
                'existing_case_type': camp.get('_existing_case_type', 'suspension'),
                'most_recent_case_date': max((c.get('created_date','') for c in sf_results.get(contact_id,{}).get('_open_ts_cases',[])), default=''),
            })
    existing_case_cids = {c['campaign_id'] for c in existing_cases}

    cases = []
    cross_dinner_fps = {fp: [] for fp in pass1_output.get('high_volume_fps', {})}

    # Sort: clusters first, then by score desc
    all_cids = sorted(pass1_output['campaigns'].keys(),
                      key=lambda c: -pass1_output['campaigns'][c]['score'])

    # Mark cluster members -- device FP clusters only
    # IP-only cluster members still appear as individual cases with a shared IP note
    # Only mark a host as a cluster_member if their cluster has at least one other member
    # that is NOT an existing case. If all cluster partners are existing cases,
    # the host should appear as an individual case rather than being dropped.
    cluster_members = set()
    for cluster in pass1_output['clusters']:
        if not cluster.get('fp'):
            continue
        members = cluster['members']
        active_members = [m for m in members if m not in existing_case_cids]
        if len(active_members) >= 2:
            # At least 2 active (non-existing-case) members -- all are cluster members
            cluster_members.update(active_members)
        # If only 1 active member, they get surfaced as an individual case, not a cluster

    # Build cluster cases -- device FP clusters only
    # IP-only clusters surface in cross_host_flags for program team, not as scored cases
    seen_cluster_member_sets = set()
    for cluster in pass1_output['clusters']:
        if not cluster.get('fp'):
            continue  # IP-only clusters go to cross_host_flags, not case cards
        members = [m for m in cluster['members'] if m in pass1_output['campaigns']]
        if len(members) < 2:
            continue
        member_set = frozenset(members)
        fp = cluster['fp']
        # Skip IP-only cluster if an identical or superset member set already appeared via device FP
        if not fp and member_set in seen_cluster_member_sets:
            continue
        seen_cluster_member_sets.add(member_set)
        # IP-based clusters (from cross_host_ips) have no device fingerprint
        ip_note = cluster.get('shared_ip_note') or 'Shared IP across cluster dinners'
        cluster_key = fp[:8] if fp else 'ip-' + '-'.join(sorted(members))[:20]
        cluster_hosts = []
        total_nourishment = 0
        nourishment_verified = True

        for cid in members:
            d = pass1_output['campaigns'][cid]
            sf = sf_results.get(d['host_id_15'], {})
            host_id_18 = sf.get('Id', sf_15_to_18(d['host_id_15']))
            n_str = 'pending Contact verification'
            if sf.get('Total_Nourishment_Received__c') is not None:
                val = sf['Total_Nourishment_Received__c']
                n_str = f"${val:,.0f} (Contact)"
                total_nourishment += val
            else:
                nourishment_verified = False

            # Build host_context for this cluster member
            app_date = str(sf.get('Host_Application_Date__c') or '')[:10] or ((_grant_app_date(sf.get('_grant_apps')) or datetime.min).strftime('%Y-%m-%d') if _grant_app_date(sf.get('_grant_apps')) else d.get('host_app', ''))
            if app_date:
                try:
                    app_dt = datetime.strptime(str(app_date)[:10], '%Y-%m-%d')
                    delta = REVIEW_DATE - app_dt
                    tenure_str = f"{delta.days // 30} months" if delta.days >= 30 else f"{delta.days} days"
                except:
                    tenure_str = 'unknown'
            else:
                tenure_str = 'unknown'

            dinners_hosted = sf.get('Number_of_times_hosted__c')
            benchmark = sf.get('Had_Benchmark_Checkin__c')
            prior_cases = sf.get('Number_of_T_S_Cases__c')
            suspended_sf = bool(sf.get('Suspended_Flag__c'))
            dnn_sf = bool(sf.get('Do_Not_Nourish__c'))
            new_host_flag = False
            if app_date:
                try:
                    app_dt = datetime.strptime(str(app_date)[:10], '%Y-%m-%d')
                    new_host_flag = (REVIEW_DATE - app_dt).days <= 90
                except:
                    pass

            host_context = {
                'tenure': tenure_str,
                'dinners_hosted': str(int(dinners_hosted)) if dinners_hosted is not None else 'pending',
                'nourishment_received': n_str,
                'future_dinners': str(len(sf.get('_future_dinners', []))),
                'dnn': 'Yes · active' if dnn_sf else 'No',
                'benchmark_call': ('Yes' if benchmark else 'No') if benchmark is not None else 'pending',
                'prior_ts_cases': str(int(prior_cases)) if prior_cases is not None else 'pending',
                'suspended': 'Yes · active' if suspended_sf else 'No',
                'new_host': f"Yes · approved {app_date}" if new_host_flag and app_date else ('No' if not new_host_flag else 'pending'),
                'unique_guests_12mo': str(int(sf['Unique_Guests_Last_12_Months__c'])) if sf.get('Unique_Guests_Last_12_Months__c') is not None else ((campaigns.get(cid, {}).get('host') or {}).get('Unique guests', '').strip() or 'pending'),
                'guest_to_host': 'Yes' if sf.get('Guest_to_Host_formula__c') else ('No' if sf.get('Guest_to_Host_formula__c') is not None else 'pending'),
                'times_attended_as_guest': str(int(sf['Times_Attended_as_Guest__c'])) if sf.get('Times_Attended_as_Guest__c') is not None else 'pending',
            }

            # Device sharing detail -- track WHICH actions tie this host to the cluster device
            camp = campaigns[cid]
            n_guests = len(camp['guests'])
            host = camp['host'] or {}

            profile_device_match = fp and host.get('Profile Created Device ID','').strip() == fp
            dinner_device_match = fp and host.get('Dinner Created Device ID','').strip() == fp
            host_rsvp_match = fp and host.get('RSVP Device Fingerprint ID','').strip() == fp
            guests_on_device = sum(1 for g in camp['guests'] if g.get('RSVP Device Fingerprint ID','').strip() == fp) if fp else 0
            guest_pct = round(100 * guests_on_device / n_guests) if n_guests > 0 else 0

            # Build explicit device action description
            device_actions = []
            if profile_device_match:
                device_actions.append('account created on this device')
            if dinner_device_match:
                device_actions.append('dinner created on this device')
            if host_rsvp_match:
                device_actions.append('host RSVPd from this device')
            if guests_on_device > 0:
                device_actions.append(f'{guests_on_device}/{n_guests} guests RSVPd from this device ({guest_pct}%)')
            device_action_str = '; '.join(device_actions) if device_actions else 'linked via shared IP'

            # Address type classification
            addr = d.get('address', '') or ''
            import re as _re
            has_street = bool(_re.search(r'\d+\s+\w', addr))
            if not addr.strip():
                addr_type = 'none'
            elif has_street:
                addr_type = 'full'
            else:
                addr_type = 'city-only'

            # Platform ID for BE link
            camp_host = (campaigns.get(cid, {}).get('host') or {}) or {}
            platform_id = str(camp_host.get('Platform ID', '') or '').split('.')[0]

            cluster_hosts.append({
                'name': d['host_name'],
                'email': sf.get('Email', ''),
                'platform_profile_id': sf.get('Platform_Profile_ID__c', ''),
                'contact_id': d['host_id_15'],
                'sf_url': SF_BASE.format(host_id_18),
                'campaign_id': cid,
                'campaign_url': SF_CAMPAIGN_BASE.format(cid),
                'opportunities': get_opportunities(campaigns.get(cid, {})),
                'platform_id': platform_id,
                'be_url': f"https://api.onetable.org/cp/events/{platform_id}" if platform_id else '',  # dinner events page (Platform ID = Campaign.PlatformID__c)
                'profile_url': f"https://api.onetable.org/cp/profiles/{str(sf.get('Platform_Profile_ID__c', '')).split('.')[0]}" if sf.get('Platform_Profile_ID__c') else '',
                'score': d['score'],
                'nourishment_received': n_str,
                'future_dinners': str(len(sf.get('_future_dinners', []))),
                'future_dinners_list': [{'id': fd['id'], 'name': fd['name'], 'date': fd['date'], 'prior_status': fd['status'], 'nourishment_sent': fd.get('nourishment_sent', False)} for fd in sf.get('_future_dinners', [])],
                'address': addr,
                'address_type': addr_type,
                'area': camp_host.get('Area', '') or '',
                'key_signals': ', '.join(
                    v['name'] for v in sorted(d['signals'].values(),
                    key=lambda x: -x['score_contribution'])[:2] if v['triggered']
                ),
                'host_context': host_context,
                # Device sharing detail
                'host_on_device': profile_device_match or dinner_device_match or host_rsvp_match,
                'guests_on_device': guests_on_device,
                'total_guests': n_guests,
                'guest_device_pct': guest_pct,
                'device_action_str': device_action_str,
                'cluster_reason': 'device fingerprint' if fp else cluster.get('shared_ip_note', 'shared IP'),
                # Combined context fields
                'applied_date': str(app_date)[:10] if app_date else '—',
                'tenure': tenure_str,
                'dinners_hosted': str(int(dinners_hosted)) if dinners_hosted is not None else 'pending',
                'prior_ts_cases': str(int(prior_cases)) if prior_cases is not None else 'pending',
                'dnn': 'Yes' if dnn_sf else 'No',
                'suspended': 'Yes' if suspended_sf else 'No',
            })

        top_score = max(d['score'] for d in [pass1_output['campaigns'][c] for c in members])
        tier = tier_from_score(top_score) or 'warning_dnn'
        # Cluster minimum is warning_dnn -- never just warning
        if tier == 'warning':
            tier = 'warning_dnn'
        nuroots_hits = sorted({pass1_output['campaigns'][c].get('nuroots_match') for c in members} - {None})
        if nuroots_hits:
            tier = 'suspension'
        combined_n = f"${total_nourishment:,.0f} combined (Contact)" if nourishment_verified else "pending Contact verification"

        # Build cluster signals from highest-scoring member
        top_cid = max(members, key=lambda c: pass1_output['campaigns'][c]['score'])
        top_d = pass1_output['campaigns'][top_cid]
        cluster_signals = build_signals_array_from_dict(top_d['signals'])

        # Determine who is sharing the device (hosts, guests, or both)
        fp_link = FP_BASE.format(fp) if fp else ''
        # Collect dinner creation FPs and guest RSVP FPs separately
        # Track which FPs appear on which hosts -- only show FPs shared across 2+ hosts
        fp_to_hosts = {}  # fp -> set of cids that use it
        host_fps_in_cluster = []
        guest_fps_in_cluster = []
        for cid in members:
            camp = campaigns[cid]
            host_row = camp.get('host') or {}
            # Dinner creation devices
            for fp_field in ('Dinner Created Device ID', 'Profile Created Device ID'):
                val = str(host_row.get(fp_field, '') or '').strip()
                if val and val not in ('nan', 'None') and len(val) > 8:
                    fp_to_hosts.setdefault(val, set()).add(cid)
            # Guest RSVP devices -- only if meaningfully concentrated (25%+ of guests)
            guest_fp_counts = {}
            for g in camp.get('guests', []):
                for fp_field in ('RSVP Device Fingerprint ID', 'Device ID'):
                    val = str(g.get(fp_field, '') or '').strip()
                    if val and val not in ('nan', 'None') and len(val) > 8:
                        guest_fp_counts[val] = guest_fp_counts.get(val, 0) + 1
            n_guests = len([g for g in camp.get('guests', []) if g.get('Member Status','') != 'Host'])
            for gfp, count in guest_fp_counts.items():
                if n_guests > 0 and count / n_guests >= 0.25:
                    fp_to_hosts.setdefault(gfp, set()).add(cid)
            if host_row.get('RSVP Device Fingerprint ID','').strip() == fp:
                host_fps_in_cluster.append(pass1_output['campaigns'][cid]['host_name'])
            for g in camp.get('guests', []):
                if g.get('RSVP Device Fingerprint ID','').strip() == fp:
                    guest_fps_in_cluster.append(pass1_output['campaigns'][cid]['host_name'])
                    break

        # Only include FPs seen on 2+ hosts -- single-host FPs are not cluster evidence
        shared_fps = {f for f, hosts in fp_to_hosts.items() if len(hosts) >= 2}
        if fp:
            shared_fps.add(fp)  # always include primary cluster FP

        # Split into creation vs RSVP-only
        all_creation_fps = set()
        for cid in members:
            host_row = (campaigns[cid].get('host') or {})
            for fp_field in ('Dinner Created Device ID', 'Profile Created Device ID'):
                val = str(host_row.get(fp_field, '') or '').strip()
                if val in shared_fps:
                    all_creation_fps.add(val)

        creation_fps = all_creation_fps & shared_fps
        rsvp_only_fps = shared_fps - creation_fps
        all_cluster_fps = shared_fps

        def fp_link_str(fps): return ' · '.join(f"[{f[:16]}...]({FP_BASE.format(f)})" for f in sorted(fps))
        if creation_fps and rsvp_only_fps:
            fp_links_str = f"Creation: {fp_link_str(creation_fps)} · RSVPs: {fp_link_str(rsvp_only_fps)}"
        elif creation_fps:
            fp_links_str = fp_link_str(creation_fps)
        elif rsvp_only_fps:
            fp_links_str = fp_link_str(rsvp_only_fps)
        else:
            fp_links_str = f"[{fp[:16]}...]({FP_BASE.format(fp)})" if fp else ''
        has_host_fp = len(host_fps_in_cluster) > 0
        has_guest_fp = len(guest_fps_in_cluster) > 0
        if has_host_fp and has_guest_fp:
            sharing_who = "hosts and guests"
        elif has_host_fp:
            sharing_who = "hosts"
        else:
            sharing_who = "guests"

        # Scores per host for display
        scores_str = ' · '.join(f"{h['name'].split()[-1]} {h['score']}" for h in cluster_hosts)

        # Build device sharing detail bullets -- frame positively (what IS happening)
        host_on_device_names = [h['name'].split()[0] for h in cluster_hosts if h['host_on_device']]
        # Build TL;DR cluster note using explicit device actions per host
        # Summarise what the shared device actually did across hosts
        # Lead with the crossover (why this is a cluster), then per-host concentrations
        hosts_with_dinner_creation = [h for h in cluster_hosts if 'dinner created on this device' in h.get('device_action_str','')]
        hosts_with_guest_rsvps = [h for h in cluster_hosts if 'guests RSVPd from this device' in h.get('device_action_str','') or 'host RSVPd from this device' in h.get('device_action_str','')]
        hosts_with_account_creation = [h for h in cluster_hosts if 'account created on this device' in h.get('device_action_str','')]

        crossover_parts = []
        if len(hosts_with_dinner_creation) > 1:
            names = ', '.join(h['name'].split()[0] for h in hosts_with_dinner_creation)
            crossover_parts.append(f"created dinners for {names}")
        if len(hosts_with_guest_rsvps) > 1:
            # Build concentration summary
            conc_parts = []
            for h in hosts_with_guest_rsvps:
                # Extract "X/Y guests" from device_action_str
                import re as _re2
                m = _re2.search(r'(\d+/\d+)\s+guests', h.get('device_action_str',''))
                if m:
                    conc_parts.append(f"{h['name'].split()[0]} ({m.group(1)})")
            if conc_parts:
                crossover_parts.append(f"RSVPd guests across multiple dinners: {', '.join(conc_parts)}")
        if len(hosts_with_account_creation) > 1:
            names = ', '.join(h['name'].split()[0] for h in hosts_with_account_creation)
            crossover_parts.append(f"created accounts for {names}")

        if crossover_parts:
            guest_breakdown = 'Same device ' + '; '.join(crossover_parts)
        elif hosts_with_guest_rsvps:
            # Device only appears in guest RSVPs -- summarize concentration per host
            conc_parts = []
            for h in hosts_with_guest_rsvps:
                import re as _re2
                m = _re2.search(r'(\d+/\d+)\s+guests', h.get('device_action_str',''))
                if m:
                    conc_parts.append(f"{h['name'].split()[0]} ({m.group(1)})")
            names_str = ', '.join(h['name'].split()[0] for h in hosts_with_guest_rsvps)
            conc_str = ', '.join(conc_parts) if conc_parts else names_str
            guest_breakdown = f"Same device RSVPd guests at all {len(members)} dinners: {conc_str}"
        else:
            guest_breakdown_parts = []
            for h in cluster_hosts:
                guest_breakdown_parts.append(f"{h['name'].split()[0]}: {h.get('device_action_str','linked via device fingerprint')}")
            guest_breakdown = ' · '.join(guest_breakdown_parts)
        host_device_str = ""  # now embedded in device_action_str per host

        cases.append({
            'id': f"cluster-{cluster_key}",
            'name': ' / '.join(d['host_name'].split()[-1] for d in [pass1_output['campaigns'][c] for c in members]),
            'email': ', '.join(h.get('email','') for h in cluster_hosts if h.get('email','')),
            'tier': tier,
            'is_cluster': True,
            'score': top_score,
            'sf_url': cluster_hosts[0]['sf_url'] if cluster_hosts else '',
            'nourishment_received': combined_n,
            'future_dinners': str(sum(len(sf_results.get(h['sf_url'].split('/')[-2], {}).get('_future_dinners', [])) for h in cluster_hosts)),
            'suspended': False,
            'dnn': False,
            'collapsed_summary': f"{len(members)}-host cluster · top score {top_score} · {combined_n}",
            'narrative_summary': None,  # Populated by agent during Pass 2 investigation
            'nuroots_match': nuroots_hits[0] if nuroots_hits else None,
            'bullets': ([f"**NuRoots device match ({', '.join(h[:8] + '...' for h in nuroots_hits)}):** automatic Suspension under the standing NuRoots rule, overriding the first-instance rule. Score is informational."] if nuroots_hits else []) + [
                (f"**{len(members)}-host cluster** linked by device{('s' if len(all_cluster_fps)>1 else '')} {fp_links_str}." if fp else f"**{len(members)}-host cluster** linked by {ip_note}."),
                f"**Guest device concentration:** {guest_breakdown}." + (f" {host_device_str}" if host_device_str else ""),
                f"**Individual scores:** {scores_str}. Score shown is the highest individual score, not a combined total.",
                f"**Combined Nourishment: {combined_n}.**",
            ],
            'signals': cluster_signals,
            'score_breakdown': top_d['score_breakdown'],
            'host_context': {
                'tenure': 'see individual cases below',
                'dinners_hosted': 'see individual cases below',
                'nourishment_received': combined_n,
                'future_dinners': str(sum(len(h.get('_future_dinners', [])) for h in [sf_results.get(ch['sf_url'].split('/')[-2], {}) for ch in cluster_hosts])),
                'dnn': 'see individual cases below',
                'benchmark_call': 'see individual cases below',
                'prior_ts_cases': 'see individual cases below',
                'suspended': 'see individual cases below',
                'new_host': 'see individual cases below',
                'unique_guests_12mo': 'see individual cases below',
            },
            'cluster_note': (
                (lambda: (
                    # Build a specific description of what the device did
                    (lambda created, rsvpd: 
                        f"Device{('s' if len(all_cluster_fps) > 1 else '')} {fp_links_str} " +
                        ("created all {n} dinners and appears in guest RSVPs. ".format(n=len(members)) if created and rsvpd else
                         "created all {n} dinners. ".format(n=len(members)) if created else
                         "appears in guest RSVPs across {n} dinners. ".format(n=len(members)))
                    )(
                        all(h.get('host_on_device') or 'dinner created on this device' in h.get('device_action_str','') for h in cluster_hosts),
                        any(h.get('guests_on_device',0) > 0 for h in cluster_hosts)
                    )
                ) if fp else f"{ip_note}. ")() +
                f"Guest overlap: {guest_breakdown}. " +
                f"Combined Nourishment: {combined_n}."
            ),
            'opportunities': [dict(o, host=h['name']) for h in cluster_hosts for o in h.get('opportunities', [])],
            'cluster_hosts': cluster_hosts,
        })

    # Individual cases (non-cluster, ordered by score desc)
    for cid in all_cids:
        if cid in cluster_members:
            continue
        if cid in existing_case_cids:
            continue
        d = pass1_output['campaigns'][cid]
        if d['score'] == 0 and not d['suspended'] and not d['dnn'] and not d.get('nuroots_match'):
            continue

        sf = sf_results.get(d['host_id_15'], {})
        camp = campaigns[cid]

        # If host has open T&S cases, surface in existing_cases rather than scored queue
        open_cases = [c for c in sf.get('_open_ts_cases', []) if _truly_open(c)]
        if open_cases:
            host = (camp.get('host') or {})
            contact_id = host.get('Contact ID', '') if host else ''
            host_id_18 = sf.get('Id', sf_15_to_18(contact_id)) if contact_id else ''
            case_refs = '; '.join(f"Case {c['case_number']} ({c['status']})" for c in open_cases)
            existing_cases.append({
                'host_name': f"{host.get('First Name','')} {host.get('Last Name','')}".strip() if host else '',
                'contact_id': contact_id,
                'sf_url': SF_BASE.format(host_id_18) if host_id_18 else '',
                'campaign_id': cid,
                'campaign_url': SF_CAMPAIGN_BASE.format(cid),
                'dinner_name': camp.get('name', ''),
                'opportunities': get_opportunities(camp),
                'campaign_status': host.get('Campaign Status', '') if host else '',
                'nourishment_received': f"${float(host.get('Total Nourishment Received', 0) or 0):,.0f}" if host else '—',
                'nourishment_eligible': f"${float(host.get('Total Eligible Nourishment', 0) or 0):,.0f}" if host else '—',
                'note': f"Open T&S case(s): {case_refs}. Score this week: {d['score']} ({d['tier']}). Review before taking new action.",
                'existing_case_type': 'open_case',
                'most_recent_case_date': max((c.get('created_date','') for c in open_cases), default=''),
            })
            existing_case_cids.add(cid)
            continue

        # Reconstruct scored_signals for case building
        scored_signals = {k: {
            'sig_key': k,
            'name': v['name'],
            'weight': v['weight'],
            'observed': v.get('observed', ''),
            'threshold': v['threshold'],
            'threshold_met': v['threshold_met'],
            'score_contribution': v['score_contribution'],
            'triggered': v['triggered'],
        } for k, v in d['signals'].items()}

        # Attach future dinner count to host row for sig20
        if camp.get('host') and sf:
            camp['host']['_future_dinner_count'] = len(sf.get('_future_dinners', []))
        case = build_case_json(cid, camp, scored_signals, d['score'],
                               d['tier'] or 'watch', sf)
        if d.get('nuroots_match'):
            case['nuroots_match'] = d['nuroots_match']
            case['bullets'] = [f"**NuRoots device match ({d['nuroots_match'][:8]}...):** automatic Suspension under the standing NuRoots rule, overriding the first-instance rule. Score is informational."] + case.get('bullets', [])
        # Resolve cross-dinner FP host names in sig2 description
        for sig in case.get('signals', []):
            if sig.get('name','').startswith('Cross-dinner') and 'other dinners:' in sig.get('name',''):
                desc = sig['name']
                import re
                cids_in_desc = re.findall(r'other dinners: ([^\)]+)\)', desc)
                for cids_str in cids_in_desc:
                    for other_cid in cids_str.split(', '):
                        other_cid = other_cid.strip()
                        other_camp = campaigns.get(other_cid, {})
                        other_host = (other_camp.get('host') or {})
                        if other_host:
                            other_name = f"{other_host.get('First Name','')} {other_host.get('Last Name','')}".strip()
                            other_dinner = other_camp.get('name', '')
                            desc = desc.replace(other_cid, f"{other_name} ({other_dinner})")
                sig['name'] = desc

        # Add ip_adjacent cluster connection note (soft link to a device FP cluster via shared IP)
        if cid in ip_adjacent_lookup and not case.get('is_cluster'):
            adj = ip_adjacent_lookup[cid]
            case['bullets'] = case.get('bullets', []) + [
                f"**Soft cluster connection:** Shares IP with member(s) of the {adj['cluster_name']} cluster ({adj['ip_note']}). "
                f"This host has their own scored signals and should be reviewed alongside that cluster, but is not a confirmed member."
            ]
            case['ip_adjacent_cluster'] = adj['cluster_name']

        # Add shared IP partner note if this host shares an IP with another scored host (non-cluster)
        elif cid in shared_ip_partners and not case.get('is_cluster'):
            ip_notes = []
            for ip, partner_cids in shared_ip_partners[cid]:
                partner_names = []
                for pcid in partner_cids:
                    pcamp = campaigns.get(pcid, {})
                    phost = (pcamp.get('host') or {})
                    if phost:
                        pname = f"{phost.get('First Name','')} {phost.get('Last Name','')}".strip()
                        partner_names.append(pname)
                if partner_names:
                    ip_notes.append(f"Shares IP {ip} with {', '.join(partner_names)} -- possible coordination, review together.")
            if ip_notes:
                case['bullets'] = case.get('bullets', []) + [f"**Shared IP:** {n}" for n in ip_notes]
        case['device_links'] = case_device_links(cid, campaigns, {k for k, v in (d.get('signals') or {}).items() if v.get('threshold_met') or v.get('score_contribution')})
        cases.append(case)

    # Wednesday mode: surface Nourishment Pause and above only
    if wednesday_mode:
        cases = [c for c in cases if c.get('tier') in ('warning_dnn', 'suspension', 'deactivation')]
        print(f"[T&S] Wednesday mode: {len(cases)} cases at Nourishment Pause or above", file=sys.stderr)

    # Cross-host flags
    cross_host_flags = []
    for addr, hosts in pass1_output['same_address'].items():
        flag_type = 'program_policy' if len(hosts) == 2 else 'confirm_rule'
        flag_hosts = []
        for h in hosts:
            sf = sf_results.get(h['contact_id'], {})
            host_id_18 = sf.get('Id', sf_15_to_18(h['contact_id']))
            flag_hosts.append({
                'name': h['name'],
                'sf_url': SF_BASE.format(host_id_18),
                'dinner': h.get('dinner_name', ''),
                'dinner_url': SF_CAMPAIGN_BASE.format(h['cid']),
                'description': (h.get('description', '') or ''),
                'eligible': h.get('eligible', '—'),
            })
        cross_host_flags.append({
            'id': f"flag-{addr[:20].replace(' ','-')}",
            'type': 'confirm_rule',
            'title': f"Same address · {addr[:50]}",
            'hosts': flag_hosts,
            'summary_bullets': [
                f"**{len(hosts)} hosts at the same address.** Confirm whether same or separate households.",
                "**One-Nourishment-per-household rule applies** if same household.",
            ],
            'flags': [
                {'label': 'Same address', 'type': 'yes'},
                {'label': 'Unit numbers unconfirmed', 'type': 'neutral'},
            ],
            'similarity_pct': None,
        })

    # PAUSED 2026-10-28 (Pammie): the weekly cross-host address review (flag cards, Google Sheet, #cross-host-address-eval post) is switched off
    # because nobody covers it for now. A same-address match is instead flagged on the case card of a host who is in the review for other
    # reasons (see cross_host_address below). A host who appears only in an address group is no longer surfaced at all.
    # TO RE-ACTIVATE: run the script with --cross-host (see ADDENDUM: CROSS-HOST ADDRESS REVIEW in ts_agent_instructions.md). The flag cards, the
    # Wednesday hold and the review screen panel all still work; only this switch keeps them off.
    if '--cross-host' in sys.argv:
        print(f"[T&S] Cross-host address review ON (--cross-host): {len(cross_host_flags)} group(s) surfaced as flag cards", file=sys.stderr)
    else:
        if cross_host_flags:
            print(f"[T&S] Cross-host address groups paused: {len(cross_host_flags)} group(s) not surfaced as flag cards; flagged on case cards only. Use --cross-host to switch the review back on", file=sys.stderr)
        cross_host_flags = []

    # IP-only groups are NOT added to cross_host_flags.
    # Shared IP without device corroboration is not actionable for the program team.
    # IP-adjacent hosts with their own scored signals surface as individual cases with a soft connection note.

    # Cross-host flags (sheet and draft to Elliana) are Thursday only: they need the full week's
    # dinner list, and Wednesday mode only sees the pre-Nourishment subset.
    if wednesday_mode and cross_host_flags:
        print(f"[T&S] Wednesday mode: {len(cross_host_flags)} cross-host flag group(s) held for Thursday's full run", file=sys.stderr)
        cross_host_flags = []

    # Note: cross-host PID batches are surfaced in insights, not cross_host_flags,
    # because single-week false positive rate is too high for program team action.
    # They become meaningful when the same batch recurs across multiple weeks.

    # High-volume device fingerprints for Weekly Insights
    known_bad = []
    for fp, count in sorted(pass1_output['high_volume_fps'].items(), key=lambda x: -x[1])[:5]:
        known_bad.append({
            'fingerprint': fp,
            'url': FP_BASE.format(fp),
            'seen_on': f"{count} dinners (high-volume)",
        })

    # Auto-generate basic pattern observations from Pass 1 data
    sus_cases = [c for c in cases if c.get('tier') == 'suspension']
    dnn_cases = [c for c in cases if c.get('tier') == 'warning_dnn']
    all_signals = [s for c in cases for s in c.get('signals', []) if s.get('score_contribution', 0) > 0]
    signal_counts = {}
    for s in all_signals:
        signal_counts[s['name']] = signal_counts.get(s['name'], 0) + 1
    top_signals = sorted(signal_counts.items(), key=lambda x: -x[1])[:5]
    bounce_cases = [c for c in cases if any('bounce' in (s.get('name','').lower()) and s.get('score_contribution',0) > 0 for s in c.get('signals',[]))]
    pid_cases = [c for c in cases if any('profile id' in (s.get('name','').lower()) and s.get('score_contribution',0) > 0 for s in c.get('signals',[]))]
    patterns = []
    if sus_cases:
        patterns.append(f"{len(sus_cases)} suspension case{'s' if len(sus_cases)>1 else ''} this week.")
    if dnn_cases:
        patterns.append(f"{len(dnn_cases)} Nourishment Pause case{'s' if len(dnn_cases)>1 else ''}.")
    if bounce_cases:
        patterns.append(f"Bounce signal present in {len(bounce_cases)}/{len(cases)} scored cases.")
    if pid_cases:
        patterns.append(f"Sequential Profile IDs in {len(pid_cases)} cases.")
    pid_batch_flags = [f for f in cross_host_flags if f.get('type') == 'pid_batch']
    ip_flags = [f for f in cross_host_flags if f.get('type') == 'shared_ip']
    addr_flags = [f for f in cross_host_flags if f.get('type') in ('confirm_rule', 'program_policy')]

    if addr_flags:
        patterns.append(f"{len(addr_flags)} same-address group{'s' if len(addr_flags)>1 else ''} routed to program team.")

    # Cross-host address flag (2026-10-28, Pammie): a host who is in the review for other reasons and shares a dinner address with another
    # host this week is flagged explicitly on their card. Never scores on its own and never creates a case.
    _same = pass1_output.get('same_address', {})
    for _c in cases:
        _hosts = ([(h.get('contact_id', ''), h.get('name', '')) for h in (_c.get('cluster_hosts') or [])] if _c.get('is_cluster')
                  else [(_c.get('contact_id', ''), _c.get('name', ''))])
        _mine = {(cid or '')[:15] for cid, _ in _hosts if cid}
        _others = []
        for _addr, _grp in _same.items():
            if not any((g.get('contact_id') or '')[:15] in _mine for g in _grp):
                continue
            for g in _grp:
                if (g.get('contact_id') or '')[:15] not in _mine and all(g.get('name') != o['name'] for o in _others):
                    _others.append({'name': g.get('name', ''), 'dinner': g.get('dinner_name', ''), 'address': g.get('address', '')})
        _c['cross_host_address'] = _others
        if _others:
            _names = ', '.join(o['name'] for o in _others[:4]) + (f" and {len(_others) - 4} more" if len(_others) > 4 else '')
            _c.setdefault('bullets', []).insert(1, f"**Cross-host address:** this host's dinner address matches {_names} this week. Households and roommates are common, so this never scores alone; check it only if the other evidence points that way.")

    # Found in the lookup (2026-11-04, Pammie): a host whose gated high-confidence signal scored because the lookup history found a recycled bounced guest list.
    for _c in cases:
        _hh = LOOKUP_HISTORY.get((_c.get('contact_id') or '')[:15])
        if _hh and any(sg.get('name') == 'Recycled bounced guest list' and (sg.get('score_contribution') or 0) > 0 for sg in _c.get('signals', [])):
            _na = _hh['addresses']
            _c['found_in_lookup'] = dict(_hh)
            _c.setdefault('bullets', []).insert(1, f"**Found in the lookup:** {_na} guest address{'es' if _na != 1 else ''} bounced and appeared at {(str(_hh['min']) + ' to ' + str(_hh['max'])) if _hh['min'] != _hh['max'] else str(_hh['max'])} of this host's dinners in the last year. That pairs with the signal that did not score alone, so both now score.")

    # Plus-ones whose bounce came from their Contact record (2026-10-22): say so on the card.
    for _c in cases:
        _cids = [h.get('campaign_id') for h in (_c.get('cluster_hosts') or [])] if _c.get('is_cluster') else [_c.get('campaign_id')]
        _n = sum(1 for _cid in _cids for g in (campaigns.get(_cid) or {}).get('guests', []) if g.get('_bounce_from_contact'))
        _d = sum((campaigns.get(_cid) or {}).get('_duplicate_guests_removed', 0) for _cid in _cids)
        _c['bounce_from_contact'] = _n
        _c['duplicate_guests_removed'] = _d
        if _n:
            _c.setdefault('bullets', []).insert(1, f"**Plus-one bounces taken from Contact records:** {_n} plus-one guest(s) had no bounce data on their Lead record, but the Contact record with the same email shows a bounce, so they are counted as bounced.")

    # Dinners outside this run's scope that share a device with a flagged dinner (2026-10-22). Context only, never scored.
    _osl = pass1_output.get('outside_scope_links', {})
    if _osl:
        for _c in cases:
            _cids = [h.get('campaign_id') for h in (_c.get('cluster_hosts') or [])] if _c.get('is_cluster') else [_c.get('campaign_id')]
            _links = []
            for _cid in _cids:
                for _l in _osl.get(_cid, []):
                    if all(_l['campaign_id'] != x['campaign_id'] for x in _links):
                        _links.append(_l)
            if _links:
                _c['linked_outside_scope'] = _links[:8]
                _txt = '; '.join(f"{l['host_name']} ({l['dinner_name'] or l['campaign_id']}, {l['status'] or 'status unknown'}, guest count met: {l['guest_count_met'] or 'unknown'}, {('in this run, scored 0' if l.get('in_run_scope') else 'outside this run scope')}{(', scores ' + str(l['one_off_score']) + ' on its own evidence: ' + {'warning': 'Warning', 'warning_dnn': 'Nourishment Pause', 'suspension': 'Suspension'}.get(l.get('one_off_tier'), '') ) if (l.get('one_off_score') or 0) > 0 else ''})" for l in _links[:4])
                _more = f" and {len(_links) - 4} more" if len(_links) > 4 else ''
                _c.setdefault('bullets', []).insert(1, f"**Linked dinners not in this review (not scored):** {_txt}{_more}. They share one of this host's devices, or a device used by 2+ of this dinner's guests; check them in Pass 2. A linked host with their own score is a lead for staff, not an automatic case.")

    # Recompute summary from final cases list -- Pass 1 summary is stale after cluster merging
    # Tier totals count HOSTS, not cases: a cluster case counts once per host in it (fixed 2026-10-14,
    # a 3-host cluster previously showed as 1 suspension). 'clusters' still counts cluster cases.
    def _hosts(c):
        return len(c.get('cluster_hosts') or []) or 1 if c.get('is_cluster') else 1
    final_summary = {
        'suspension': sum(_hosts(c) for c in cases if c.get('tier') in ('suspension', 'deactivation')),
        'warning_dnn': sum(_hosts(c) for c in cases if c.get('tier') == 'warning_dnn'),
        'warning': sum(_hosts(c) for c in cases if c.get('tier') == 'warning'),
        'clusters': len([c for c in cases if c.get('is_cluster')]),
        'cluster_hosts': sum(len(c.get('cluster_hosts', [])) for c in cases if c.get('is_cluster')),
        'opportunity_cases': len([c for c in cases if c.get('opportunities')]) + len([e for e in existing_cases if e.get('opportunities')]),
        # High-Nourishment coaching candidates (Warning tier, score 5+, $2,500+); the agent verifies and creates the coaching cases
        'high_nourishment': len([c for c in cases if c.get('high_nourishment')]),
        # Hosts who meet the coaching bars while the path is paused (standard Warning; counted so staff can see them)
        'coaching_paused_candidates': len([c for c in cases if c.get('coaching_paused_candidate')]),
    }
    high_nourishment_hosts = [
        {'name': c.get('name'), 'score': c.get('score'), 'nourishment_received': c.get('nourishment_received'),
         'dinner_name': c.get('dinner_name'), 'sf_url': c.get('sf_url')}
        for c in cases if c.get('high_nourishment')
    ]

    # Accumulator row (added 2026-10-14): pre-filled from the script's tiers so the agent copies it into the
    # T&S Weekly Run Accumulator instead of building it by hand. Counts are by host. Case numbers, dinners
    # actually moved to Not Approved, and guest case ranges only exist after Salesforce actions, so the
    # agent fills them in after post-action verification and adjusts counts for any staff tier changes.
    def _tier_hosts(tiers):
        out = []
        for c in cases:
            if c.get('tier') not in tiers:
                continue
            if c.get('is_cluster') and c.get('cluster_hosts'):
                out += [{'name': h.get('name', ''), 'campaign_id': h.get('campaign_id', '')} for h in c['cluster_hosts']]
            else:
                out.append({'name': c.get('name', ''), 'campaign_id': c.get('campaign_id', '')})
        return out
    _sus = _tier_hosts(('suspension', 'deactivation'))
    _dnn = _tier_hosts(('warning_dnn',))
    _warn = _tier_hosts(('warning',))
    _high_n = len([c for c in cases if c.get('high_nourishment') and c.get('tier') == 'warning' and not c.get('is_cluster')])
    accumulator_row = {
        'week_of': DINNER_FRIDAY.strftime('%Y-%m-%d'),
        'run': 'Wednesday' if wednesday_mode else 'Thursday',
        'run_date': datetime.now().strftime('%Y-%m-%d'),
        'cases': len(_sus) + len(_dnn) + len(_warn),
        'dnn': len(_dnn),
        'dnn_dinners_not_approved': None,          # agent: from post-action verification
        'suspensions': len(_sus),
        'suspension_last_names': sorted({(h['name'].split() or [''])[-1] for h in _sus} - {''}),
        'suspension_dinners_not_approved': None,   # agent: from post-action verification
        'warnings': len(_warn),                    # includes High-Nourishment coaching candidates (they are Warning tier)
        'high_nourishment': _high_n,               # Warning hosts on the $2,500+ coaching path (script candidates; agent verifies)
        'warnings_excluding_coaching': len(_warn) - _high_n,
        'clusters': final_summary['clusters'],
        'case_numbers': {'suspension': [], 'dnn': [], 'warning': []},  # agent: after cases are created
        'guest_case_ranges': '',                   # agent: e.g. "00004300-00004340"
        'notes': '',
        '_hosts': {'suspension': _sus, 'dnn': _dnn, 'warning': _warn},  # for the agent; not written to the doc
    }

    # Deep dive data request (added 2026-10-18, for now): MEDIUM-confidence hosts at the low end of the
    # Nourishment Pause ("not nourishing") tier (score 9-13) get a deep dive pull so the case is better informed. Both Wednesday and Thursday runs surface this tier. Individual cases only
    # (clusters get the device-file review instead). The host emails are output comma separated so staff can
    # paste them into the Salesforce deep dive report filter.
    LONGITUDINAL_MAX_SCORE = 13   # low end of the Nourishment Pause tier (9-17); change here to widen or narrow
    LONGITUDINAL_CONFIDENCE = 'Medium'   # only medium-confidence cases; High confidence is already clear enough
    _lg_hosts, _seen_lg = [], set()
    for c in cases:
        if c.get('tier') not in ('warning_dnn', 'warning') or c.get('is_cluster'):
            continue
        if (c.get('score') or 0) > LONGITUDINAL_MAX_SCORE:
            continue
        # Who gets the pull: (a) Medium-confidence Nourishment Pause cases; (b) High confidence only because of paired
        # 100% sequential Profile IDs (Pammie, 2026-10-18); (c) NEW 2026-10-22 (Pammie): any case resting on exactly ONE
        # high-confidence signal, at Warning or Nourishment Pause, because one strong signal alone should not decide a case.
        _hc = set(c.get('high_confidence_signals') or [])
        _only_seq = (c.get('confidence') == 'High' and _hc == {'sig14'})
        _single_hc = (c.get('confidence') == 'High' and len(_hc) == 1)
        _medium_pause = (c.get('tier') == 'warning_dnn' and c.get('confidence') == LONGITUDINAL_CONFIDENCE)
        if not (_medium_pause or _only_seq or _single_hc):
            continue
        em = (c.get('email') or '').strip().lower()
        if not em or em in _seen_lg:
            continue
        _seen_lg.add(em)
        _lg_hosts.append({'name': c.get('name', ''), 'email': em, 'campaign_id': c.get('campaign_id', ''), 'score': c.get('score')})
    longitudinal_request = {
        'count': len(_lg_hosts),
        'emails_csv': ', '.join(h['email'] for h in _lg_hosts),
        'hosts': _lg_hosts,
        'applies_to': 'Individual cases (score 13 or lower) that are Medium-confidence Nourishment Pause, or rest on exactly one high-confidence signal at Warning or Nourishment Pause (including paired 100% sequential Profile IDs); Warning cases surface on Thursday runs only',
    }

    ts_ui_data = {
        'run': {
            'week_of': DINNER_FRIDAY.strftime('%Y-%m-%d'),
            'run_date': datetime.now().strftime('%Y-%m-%d'),
            'dinners_reviewed': pass1_output['total_dinners'],
            'summary': final_summary,
            'high_nourishment_hosts': high_nourishment_hosts,
            'coaching_path_paused': not COACHING_PATH_ENABLED,   # paused 2026-12-01; the review screen and agent read this
            'linked_hosts_with_own_evidence': [{'name': l['host_name'], 'score': l['one_off_score'], 'tier': l.get('one_off_tier'),
                                                'dinner': l.get('dinner_name'), 'status': l.get('status'), 'linked_to': c.get('name')}
                                               for c in cases for l in (c.get('linked_outside_scope') or []) if (l.get('one_off_score') or 0) > 0],
            'field_alerts': pass1_output.get('field_alerts', []),
            'lookup_hosts': {'counts': (pass1_output.get('lookup_hosts') or {}).get('counts', {}), 'hosts': (pass1_output.get('lookup_hosts') or {}).get('groups', {}),
                             'creation_device_links': (pass1_output.get('lookup_hosts') or {}).get('creation_device_links', {})},
            'wednesday_mode': wednesday_mode,

        },
        'existing_cases': existing_cases,
        'cases': cases,
        'cross_host_flags': cross_host_flags,
        'insights': {
            'patterns': ' '.join(patterns),
            'emerging_trends': '',
            'proposed_signal_updates': [],
            'open_questions': [],
            'known_bad_devices': known_bad,
            'below_threshold': pass1_output.get('below_threshold', [])[:40],
            'top_signals_this_week': [{'name': n, 'count': c} for n, c in top_signals],
        },
        'slack_summary': {
            'week_of': DINNER_FRIDAY.strftime('%Y-%m-%d'),
            'totals': final_summary,
            'actioned': [],
            'trends': '',
            'urgent': None,
        },
        'accumulator_row': accumulator_row,
        'longitudinal_request': longitudinal_request,
    }

    return ts_ui_data


def build_signals_array_from_dict(signals_dict):
    """Build signals array from already-serialized dict (for clusters)."""
    out = []
    for k, v in sorted(signals_dict.items(), key=lambda x: -x[1]['score_contribution']):
        if v['triggered']:
            out.append({
                'name': v['name'],
                'triggered': True,
                'weight': v['weight'],
                'observed': v.get('observed', ''),
                'threshold': v['threshold'],
                'threshold_met': v['threshold_met'],
                'score_contribution': v['score_contribution'],
            })
    for k, v in sorted(signals_dict.items(), key=lambda x: x[0]):
        if not v['triggered']:
            out.append({
                'name': v['name'],
                'triggered': False,
                'weight': v['weight'],
                'observed': v.get('observed', None),
                'threshold': v['threshold'],
                'threshold_met': False,
                'score_contribution': 0,
            })
    return out


def run_pass2(pass1_output, sf):
    """
    Query Salesforce for all flagged hosts.
    sf: simple_salesforce.Salesforce instance
    Returns dict of contact_id_15 -> SF Contact record
    """
    CONTACT_FIELDS = [
        'Id', 'FirstName', 'LastName', 'Email',
        'Total_Nourishment_Received__c', 'Do_Not_Nourish__c', 'Suspended_Flag__c',
        'Flag__c', 'Flag_Reason__c', 'Total_Misuse_Score__c', 'Number_of_T_S_Cases__c',
        'Platform_Profile_ID__c', 'Number_of_times_hosted__c',
        'Unique_Guests_Last_12_Months__c', 'Had_Benchmark_Checkin__c',
        'Host_Application_Date__c',
        'Guest_to_Host_formula__c', 'Times_Attended_as_Guest__c',
    ]

    all_ids = list(set(
        d['host_id_15'] for d in pass1_output['campaigns'].values()
        if d.get('host_id_15') and d.get('tier') != 'warning'
    ))
    print(f"[T&S] Pass 2: querying {len(all_ids)} contacts (warning cases skipped)...", file=sys.stderr)

    sf_results = {}
    BATCH = 50  # Salesforce IN clause limit
    fields_str = ', '.join(CONTACT_FIELDS)

    for i in range(0, len(all_ids), BATCH):
        batch = all_ids[i:i+BATCH]
        ids_str = "', '".join(batch)
        soql = f"SELECT {fields_str} FROM Contact WHERE Id IN ('{ids_str}') LIMIT {BATCH}"
        try:
            result = sf.query(soql)
            for record in result['records']:
                # Index by 15-char ID for lookup
                id18 = record['Id']
                id15 = id18[:15]
                sf_results[id15] = record
                sf_results[id18] = record  # also index by 18-char
            print(f"[T&S]   batch {i//BATCH + 1}: {len(result['records'])} records", file=sys.stderr)
        except Exception as e:
            print(f"[T&S]   batch {i//BATCH + 1} error: {e}", file=sys.stderr)

    print(f"[T&S] Pass 2 complete: {len(sf_results)//2} contacts retrieved", file=sys.stderr)

    # ── Future dinners query ─────────────────────────────────────────────────
    # Query upcoming campaigns hosted by flagged contacts
    future_dinners_by_contact = {}
    today_str = REVIEW_DATE.strftime('%Y-%m-%d')
    try:
        # Build set of 18-char IDs for the query
        ids_18 = list(set(r['Id'] for r in sf_results.values() if 'Id' in r))
        for i in range(0, len(ids_18), 50):
            batch = ids_18[i:i+50]
            ids_str = "', '".join(batch)
            # today_str is this week's review date -- use +1 day to exclude current dinner
            from datetime import timedelta
            future_start = (REVIEW_DATE + timedelta(days=1)).strftime('%Y-%m-%d')
            future_soql = (
                f"SELECT CampaignId, Campaign.Name, Campaign.StartDate, Campaign.Status, "
                f"Campaign.Do_Not_Nourish__c, ContactId "
                f"FROM CampaignMember "
                f"WHERE Status = 'Host' "
                f"AND ContactId IN ('{ids_str}') "
                f"AND Campaign.StartDate >= {future_start} "
                f"AND Campaign.Status NOT IN ('Not Approved', 'Aborted', 'Not Nourishing') "
                f"ORDER BY Campaign.StartDate ASC "
                f"LIMIT 200"
            )
            result = sf.query(future_soql)
            for rec in result.get('records', []):
                cid = rec.get('ContactId', '')
                if cid not in future_dinners_by_contact:
                    future_dinners_by_contact[cid] = []
                status = rec.get('Campaign', {}).get('Status', '')
                SENT_STATUSES = {
                    'sent nourishment',
                    'sent nourishment, confirmation email sent',
                    'partial nourishment sent',
                }
                future_dinners_by_contact[cid].append({
                    'id': rec.get('CampaignId', ''),
                    'name': rec.get('Campaign', {}).get('Name', ''),
                    'date': rec.get('Campaign', {}).get('StartDate', ''),
                    'status': status,
                    'nourishment_sent': status.lower() in SENT_STATUSES,
                    'dnn': rec.get('Campaign', {}).get('Do_Not_Nourish__c', False),
                })
        print(f"[T&S] Future dinners: {len(future_dinners_by_contact)} hosts with upcoming dinners", file=sys.stderr)
    except Exception as e:
        print(f"[T&S] Future dinners query error: {e}", file=sys.stderr)

    # Attach future dinner counts to sf_results for easy lookup
    for id18, record in sf_results.items():
        if len(id18) == 18:
            future = future_dinners_by_contact.get(id18, [])
            record['_future_dinners'] = future

    # ── Open T&S cases query ─────────────────────────────────────────────────
    # Flag any flagged host who already has an open T&S case -- surfaces in existing_cases
    open_cases_by_contact = {}
    try:
        ids_18 = list(set(r['Id'] for r in sf_results.values() if 'Id' in r))
        for i in range(0, len(ids_18), 30):
            batch = ids_18[i:i+30]
            ids_str = "', '".join(batch)
            cases_soql = (
                f"SELECT Id, CaseNumber, Subject, Status, ContactId, T_S_Type__c, CreatedDate "
                f"FROM Case "
                f"WHERE ContactId IN ('{ids_str}') "
                f"AND (T_S_Type__c = 'Misuse of Platform' OR Subject LIKE '%Trust and Safety%' OR Subject LIKE '%T&S%') "
                f"AND Status != 'Closed' "
                f"LIMIT 100"
            )
            result = sf.query(cases_soql)
            for rec in result.get('records', []):
                cid = rec.get('ContactId', '')
                if cid not in open_cases_by_contact:
                    open_cases_by_contact[cid] = []
                open_cases_by_contact[cid].append({
                    'id': rec.get('Id', ''),
                    'case_number': rec.get('CaseNumber', ''),
                    'subject': rec.get('Subject', ''),
                    'status': rec.get('Status', ''),
                    'created_date': rec.get('CreatedDate', '')[:10] if rec.get('CreatedDate') else '',
                })
        print(f"[T&S] Open T&S cases: found for {len(open_cases_by_contact)} contacts", file=sys.stderr)
    except Exception as e:
        print(f"[T&S] Open T&S cases query error: {e}", file=sys.stderr)

    # Attach open cases to sf_results
    for id18, record in sf_results.items():
        if len(id18) == 18:
            record['_open_ts_cases'] = open_cases_by_contact.get(id18, [])

    return sf_results


def connect_salesforce():
    """
    Connect to Salesforce using environment variables or prompt.
    Expects SF_INSTANCE_URL and SF_ACCESS_TOKEN env vars,
    or SF_USERNAME, SF_PASSWORD, SF_SECURITY_TOKEN, SF_DOMAIN.
    """
    import os
    try:
        from simple_salesforce import Salesforce, SalesforceLogin
    except ImportError:
        print("[T&S] simple-salesforce not installed. Run: pip install simple-salesforce --break-system-packages", file=sys.stderr)
        return None

    instance_url = os.environ.get('SF_INSTANCE_URL')
    access_token = os.environ.get('SF_ACCESS_TOKEN')

    if instance_url and access_token:
        sf = Salesforce(instance_url=instance_url, session_id=access_token)
        print("[T&S] Salesforce connected via access token", file=sys.stderr)
        return sf

    username = os.environ.get('SF_USERNAME')
    password = os.environ.get('SF_PASSWORD')
    token = os.environ.get('SF_SECURITY_TOKEN', '')
    domain = os.environ.get('SF_DOMAIN', 'login')

    if username and password:
        sf = Salesforce(username=username, password=password,
                        security_token=token, domain=domain)
        print(f"[T&S] Salesforce connected as {username}", file=sys.stderr)
        return sf

    print("[T&S] No Salesforce credentials found. Set SF_INSTANCE_URL + SF_ACCESS_TOKEN or SF_USERNAME + SF_PASSWORD + SF_SECURITY_TOKEN.", file=sys.stderr)
    return None


def add_agent_layer(ts_ui_data, pass1_output):
    """
    Placeholder for agent-written content.
    The agent fills in these fields after reviewing the structured output.
    The script leaves them as empty strings / empty lists.
    Agent is ONLY permitted to populate these specific fields -- nothing else.
    """
    # These are the only fields the agent may write:
    AGENT_WRITABLE = {
        'insights.patterns',           # Cross-case patterns observed this week
        'insights.emerging_trends',    # New tactics identified
        'insights.proposed_signal_updates',  # 3+ cases required
        'insights.open_questions',     # Judgment calls for staff
        'cases[*].bullets',            # Context-specific notes (max 2 additional bullets per case)
        'cases[*].cluster_note',       # Cluster banner text
        'slack_summary.trends',        # 2-3 sentence plain language summary
        'slack_summary.urgent',        # Time-sensitive items
    }
    # The script has already populated everything else.
    # Agent may NOT modify: name, sf_url, score, tier, signals, score_breakdown,
    # host_context, nourishment_received, collapsed_summary, suspended, dnn
    return ts_ui_data


OUT_DIR = '/home/claude'


def _out(name):
    """Output path (2026-10-29): --out-dir DIR sends everything a run writes to DIR, so a diagnostic run cannot overwrite the review JSON."""
    os.makedirs(OUT_DIR, exist_ok=True)
    return os.path.join(OUT_DIR, name)


def _has_staff_work(d):
    """True if a review JSON already carries staff work: tier overrides, dismissals or applied deep dive findings."""
    return any(c.get('tier_override') or c.get('dismissed') or c.get('longitudinal') for c in d.get('cases', []))


def _effective_tier(case):
    """A case's tier after any staff tier_override ({"to_tier": ...}, older runs used "tier"); unknown tiers are ignored."""
    if case.get('dismissed'):
        return 'dismiss'                      # staff dismissed the host: no misuse found, no case, no files (2026-10-29)
    o = case.get('tier_override') or {}
    to = o.get('to_tier') or o.get('tier')
    return to if to in ('warning', 'warning_dnn', 'suspension', 'deactivation') else case.get('tier', '')


def _member_tier(case, m):
    """Final tier of one cluster member. A member can carry its own tier_override or dismissed, so staff can split a cluster
    (2026-11-05, Pammie); otherwise the member takes the cluster's final tier."""
    if m.get('dismissed'):
        return 'dismiss'
    o = m.get('tier_override') or {}
    to = o.get('to_tier') or o.get('tier')
    return to if to in ('warning', 'warning_dnn', 'suspension', 'deactivation') else _effective_tier(case)


def _member_is_coaching(case, m):
    """A cluster member on the coaching path: final tier Warning and either a staff coaching_exception or the usual score and Nourishment bars."""
    if not COACHING_PATH_ENABLED:
        return False                        # path paused 2026-12-01: no host is on the coaching path
    if _member_tier(case, m) != 'warning':
        return False
    if m.get('coaching_exception') or m.get('high_nourishment'):
        return True
    return (m.get('score') or 0) >= HIGH_NOURISHMENT_MIN_SCORE and _money(m.get('nourishment_received')) >= HIGH_NOURISHMENT_THRESHOLD


def _money(v):
    """'$3,460' -> 3460.0; anything unreadable -> 0.0."""
    try:
        return float(re.sub(r'[^0-9.]', '', str(v or '')) or 0)
    except ValueError:
        return 0.0


def _is_coaching(c):
    """A coaching-path case: final tier Warning with score and lifetime Nourishment at or above the thresholds. Counts staff downgrades from
    Nourishment Pause too (2026-10-29), not only hosts the script flagged as Warning."""
    if not COACHING_PATH_ENABLED:
        return False                        # path paused 2026-12-01: no host is on the coaching path
    if c.get('is_cluster') or c.get('dismissed') or _effective_tier(c) != 'warning':
        return False
    if c.get('high_nourishment') or c.get('coaching_exception'):      # coaching_exception: staff exception to the score or Nourishment bar (2026-11-05)
        return True
    return (c.get('score') or 0) >= HIGH_NOURISHMENT_MIN_SCORE and _money(c.get('nourishment_received')) >= HIGH_NOURISHMENT_THRESHOLD


def recount_ts_ui_data(d):
    """Recompute run.summary and accumulator_row counts from the cases AFTER staff tier overrides (2026-10-22), so the
    accumulator row and the combined Slack are built from final tiers instead of being corrected by hand. Case numbers,
    dinners moved, guest case ranges and notes are left exactly as they are. Returns (before, after) count dicts."""
    cases = d.get('cases', [])
    def _hostlist(tiers):
        out = []
        for c in cases:
            if c.get('is_cluster') and c.get('cluster_hosts'):
                out += [{'name': h.get('name', ''), 'campaign_id': h.get('campaign_id', '')} for h in c['cluster_hosts']
                        if _member_tier(c, h) in tiers]
            elif _effective_tier(c) in tiers:
                out.append({'name': c.get('name', ''), 'campaign_id': c.get('campaign_id', '')})
        return out
    sus, dnn, warn = _hostlist(('suspension', 'deactivation')), _hostlist(('warning_dnn',)), _hostlist(('warning',))
    # A coaching candidate stays a coaching candidate only while its final tier is still Warning
    high_n = (len([c for c in cases if _is_coaching(c)])
              + sum(1 for c in cases if c.get('is_cluster') for h in (c.get('cluster_hosts') or []) if _member_is_coaching(c, h)))
    run = d.setdefault('run', {})
    summ = run.setdefault('summary', {})
    acc = d.setdefault('accumulator_row', {})
    before = {'suspension': summ.get('suspension'), 'warning_dnn': summ.get('warning_dnn'), 'warning': summ.get('warning'),
              'high_nourishment': summ.get('high_nourishment'), 'cases': acc.get('cases')}
    summ.update({
        'suspension': len(sus), 'warning_dnn': len(dnn), 'warning': len(warn),
        'high_nourishment': high_n,
    })
    acc.update({
        'cases': len(sus) + len(dnn) + len(warn), 'dnn': len(dnn), 'suspensions': len(sus),
        'suspension_last_names': sorted({(h['name'].split() or [''])[-1] for h in sus} - {''}),
        'warnings': len(warn), 'high_nourishment': high_n, 'warnings_excluding_coaching': len(warn) - high_n,
        '_hosts': {'suspension': sus, 'dnn': dnn, 'warning': warn},
    })
    dismissed = [c.get('name') for c in cases if c.get('dismissed')] + [h.get('name') for c in cases if c.get('is_cluster') for h in (c.get('cluster_hosts') or []) if h.get('dismissed')]
    summ['dismissed'] = len(dismissed)
    run['dismissed'] = dismissed
    _have = {h.get('name'): h for h in run.get('high_nourishment_hosts', [])}
    run['high_nourishment_hosts'] = [_have.get(c.get('name')) or {'name': c.get('name'), 'score': c.get('score'),
                                                                   'nourishment_received': c.get('nourishment_received'),
                                                                   'contact_id': c.get('contact_id'), 'staff_downgrade': True}
                                     for c in cases if _is_coaching(c)] + [
        {'name': h.get('name'), 'score': h.get('score'), 'nourishment_received': h.get('nourishment_received'), 'contact_id': h.get('contact_id'),
         'staff_downgrade': True, 'cluster_member': True}
        for c in cases if c.get('is_cluster') for h in (c.get('cluster_hosts') or []) if _member_is_coaching(c, h)]
    overridden = [c.get('name') for c in cases if _effective_tier(c) != c.get('tier')]
    run['counts_recounted_for_overrides'] = overridden
    after = {'suspension': summ['suspension'], 'warning_dnn': summ['warning_dnn'], 'warning': summ['warning'],
             'high_nourishment': high_n, 'cases': acc['cases']}
    return before, after


def pass2_queries(pass1_output, skip_lookups=False):
    """The exact Salesforce queries Pass 2 needs, for the Salesforce MCP connector (2026-10-22). Same queries the legacy built-in connection ran,
    but for EVERY flagged host (Warning hosts too: High-Nourishment candidates need the Contact's Nourishment total checked), in batches.
    Returns a list of {name, soql}. Save the results as one JSON file ({contact_id: record}) and pass it back with --sf-results."""
    CONTACT_FIELDS = [
        'Id', 'FirstName', 'LastName', 'Email',
        'Total_Nourishment_Received__c', 'Do_Not_Nourish__c', 'DNN_Reason__c', 'Suspended_Flag__c',
        'Flag__c', 'Flag_Reason__c', 'Total_Misuse_Score__c', 'Number_of_T_S_Cases__c',
        'Platform_Profile_ID__c', 'Number_of_times_hosted__c',
        'Unique_Guests_Last_12_Months__c', 'Had_Benchmark_Checkin__c',
        'Host_Application_Date__c', 'Guest_to_Host_formula__c', 'Times_Attended_as_Guest__c',
    ]
    ids15 = sorted({d['host_id_15'] for d in pass1_output.get('campaigns', {}).values() if d.get('host_id_15')})
    ids18 = [sf_15_to_18(i) if len(i) == 15 else i for i in ids15]
    future_start = (REVIEW_DATE + timedelta(days=1)).strftime('%Y-%m-%d')
    out = []
    for i in range(0, len(ids18), 50):
        ids_str = "', '".join(ids18[i:i + 50])
        out.append({'name': f'contacts batch {i // 50 + 1}',
                    'soql': f"SELECT {', '.join(CONTACT_FIELDS)} FROM Contact WHERE Id IN ('{ids_str}') LIMIT 50"})
    for i in range(0, len(ids18), 50):
        ids_str = "', '".join(ids18[i:i + 50])
        out.append({'name': f'future dinners batch {i // 50 + 1} (save as each Contact\'s _future_dinners: id, name, date, status, prior_status, nourishment_sent, dnn)',
                    'soql': ("SELECT CampaignId, Campaign.Name, Campaign.StartDate, Campaign.Status, Campaign.Do_Not_Nourish__c, ContactId "
                             "FROM CampaignMember WHERE Status = 'Host' "
                             f"AND ContactId IN ('{ids_str}') AND Campaign.StartDate >= {future_start} "
                             "AND Campaign.Status NOT IN ('Not Approved', 'Aborted', 'Not Nourishing') "
                             "ORDER BY Campaign.StartDate ASC LIMIT 200")})
    for i in range(0, len(ids18), 30):
        ids_str = "', '".join(ids18[i:i + 30])
        out.append({'name': f'open Trust and Safety cases batch {i // 30 + 1} (save as each Contact\'s _open_ts_cases)',
                    'soql': ("SELECT Id, CaseNumber, Subject, Status, Trust_and_Safety_Status__c, ContactId, T_S_Type__c, CreatedDate FROM Case "
                             f"WHERE ContactId IN ('{ids_str}') "
                             "AND (T_S_Type__c = 'Misuse of Platform' OR Subject LIKE '%Trust and Safety%' OR Subject LIKE '%T&S%') "
                             "AND Status != 'Closed' LIMIT 100")})
    for i in range(0, len(ids18), 40):
        ids_str = "', '".join(ids18[i:i + 40])
        out.append({'name': f"grant applications batch {i // 40 + 1} (save as each Contact's _grant_apps; used when the Contact's Host_Application_Date__c is blank)",
                    'soql': ("SELECT Primary_Applicant__c, CreatedDate, Application_Date__c, Date_Host_Approved__c, Application_Status__c FROM Grant_Applicant__c "
                             f"WHERE Primary_Applicant__c IN ('{ids_str}') ORDER BY Primary_Applicant__c, CreatedDate LIMIT 200")})
    # Plus-one bounce lookup (2026-10-22): list these FIRST so the agent runs them before the host queries
    # Once --contact-bounces is supplied the lookup is done: do not relist emails that were already checked (2026-10-28)
    cands = [] if skip_lookups else [e.replace("'", chr(92) + "'") for e in pass1_output.get('lead_bounce_candidates', [])]
    lookups = []
    for i in range(0, len(cands), 40):
        em = "', '".join(cands[i:i + 40])
        lookups.append({'name': f'plus-one bounce lookup batch {i // 40 + 1} (save the rows exactly as returned into the --contact-bounces file; if any rows come back, rerun this command with --contact-bounces so the host queries cover every host flagged after the correction)',
                        'soql': f"SELECT Email, Mandrill_Bounce_Reason__c, Mandrill_Bounce_Time_Date__c FROM Contact WHERE Email IN ('{em}') AND Mandrill_Bounce_Time_Date__c != null LIMIT 200"})
    # Lookup-only hosts (2026-11-04): Contact and open Trust and Safety cases only (future dinners matter only for case hosts).
    lk_ids = [sf_15_to_18(i) if len(i) == 15 else i for i in (pass1_output.get('lookup_hosts') or {}).get('union_ids', [])]
    tag = 'LOOKUP-ONLY, read only (save these rows in a separate lookup file, NOT in the --sf-results file)'
    for i in range(0, len(lk_ids), 50):
        ids_str = "', '".join(lk_ids[i:i + 50])
        out.append({'name': f'{tag}: contacts batch {i // 50 + 1}',
                    'soql': f"SELECT {', '.join(CONTACT_FIELDS)} FROM Contact WHERE Id IN ('{ids_str}') LIMIT 50"})
    for i in range(0, len(lk_ids), 30):
        ids_str = "', '".join(lk_ids[i:i + 30])
        out.append({'name': f'{tag}: open Trust and Safety cases batch {i // 30 + 1}',
                    'soql': ("SELECT Id, CaseNumber, Subject, Status, Trust_and_Safety_Status__c, ContactId, T_S_Type__c, CreatedDate FROM Case "
                             f"WHERE ContactId IN ('{ids_str}') "
                             "AND (T_S_Type__c = 'Misuse of Platform' OR Subject LIKE '%Trust and Safety%' OR Subject LIKE '%T&S%') "
                             "AND Status != 'Closed' LIMIT 100")})
    for i in range(0, len(lk_ids), 40):
        ids_str = "', '".join(lk_ids[i:i + 40])
        out.append({'name': f'{tag}: grant applications batch {i // 40 + 1} (the application date when the Contact\'s is blank)',
                    'soql': ("SELECT Primary_Applicant__c, CreatedDate, Application_Date__c, Date_Host_Approved__c, Application_Status__c FROM Grant_Applicant__c "
                             f"WHERE Primary_Applicant__c IN ('{ids_str}') ORDER BY Primary_Applicant__c, CreatedDate LIMIT 200")})
    dev_ids = [d for d in (pass1_output.get('lookup_hosts') or {}).get('device_ids', []) if len(d) == 32 and d not in DEVICE_ACCOUNTS]
    dsince = (REVIEW_DATE - timedelta(days=365)).strftime('%Y-%m-%dT00:00:00Z')
    for i in range(0, len(dev_ids), 100):
        ids_str = "', '".join(dev_ids[i:i + 100])
        out.append({'name': (f'{tag}: device accounts batch {i // 100 + 1} (how many different accounts used each shared device in the last year; '
                             'save the rows exactly as returned and pass the file with --device-accounts, then rebuild)'),
                    'soql': ("SELECT Device_ID__c, COUNT_DISTINCT(ContactId) accounts FROM CampaignMember "
                             f"WHERE Device_ID__c IN ('{ids_str}') AND CreatedDate >= {dsince} GROUP BY Device_ID__c")})
    hist_ids = [sf_15_to_18(i) if len(i) == 15 else i for i in (pass1_output.get('lookup_hosts') or {}).get('history_ids', [])]
    since = (REVIEW_DATE - timedelta(days=365)).strftime('%Y-%m-%d')
    for i in range(0, len(hist_ids), 40):
        ids_str = "', '".join(hist_ids[i:i + 40])
        out.append({'name': (f'{tag}: history batch {i // 40 + 1} (recycled bounced guest addresses for hosts with a gated high-confidence signal; '
                             'save the rows exactly as returned and pass the file with --lookup-history)'),
                    'soql': ("SELECT Campaign.Host__c, Campaign_Member_Email__c, COUNT_DISTINCT(CampaignId) dinners FROM CampaignMember "
                             f"WHERE Campaign.Host__c IN ('{ids_str}') AND Status != 'Host' AND Campaign_Member_Email__c != null "
                             f"AND Contact.Mandrill_Bounce_Time_Date__c != null AND Campaign.StartDate >= {since} "
                             "GROUP BY Campaign.Host__c, Campaign_Member_Email__c HAVING COUNT_DISTINCT(CampaignId) >= 2")})
    return lookups + out


def load_sf_results(path):
    """Read a Pass 2 results file: JSON {contact_id: record}. Records use the Salesforce Contact field API names (Id, FirstName, LastName,
    Email, Total_Nourishment_Received__c, Platform_Profile_ID__c, Number_of_times_hosted__c, Host_Application_Date__c,
    Number_of_T_S_Cases__c, Do_Not_Nourish__c, DNN_Reason__c, Suspended_Flag__c, Flag__c, Flag_Reason__c, Total_Misuse_Score__c,
    Unique_Guests_Last_12_Months__c, Had_Benchmark_Checkin__c, Guest_to_Host_formula__c, Times_Attended_as_Guest__c) plus
    _future_dinners (list of {id, name, date, status, prior_status, nourishment_sent, dnn}) and _open_ts_cases (list).
    Keys may be 15 or 18 characters; both forms are made available because the script looks hosts up by the 15-character ID."""
    SENT = {'sent nourishment', 'sent nourishment, confirmation email sent', 'partial nourishment sent'}

    def _norm_dinner(d):
        # Accepts the raw CampaignMember row from the future-dinners query ({CampaignId, Campaign: {Name, StartDate, Status,
        # Do_Not_Nourish__c}}) or the tidy shape; always returns the tidy shape the build step reads.
        if not isinstance(d, dict):
            return d
        if 'CampaignId' in d or isinstance(d.get('Campaign'), dict):
            c = d.get('Campaign') or {}
            st = c.get('Status', '') or d.get('status', '')
            return {'id': d.get('CampaignId') or d.get('id', ''), 'name': c.get('Name', '') or d.get('name', ''),
                    'date': c.get('StartDate', '') or d.get('date', ''), 'status': st, 'prior_status': st,
                    'nourishment_sent': str(st).lower() in SENT, 'dnn': bool(c.get('Do_Not_Nourish__c', d.get('dnn', False)))}
        d = dict(d)
        d.setdefault('prior_status', d.get('status', ''))
        d.setdefault('nourishment_sent', str(d.get('status', '')).lower() in SENT)
        return d

    def _norm_case(c):
        # Accepts the raw Case row from the open Trust and Safety cases query or the tidy shape.
        if isinstance(c, dict) and 'CaseNumber' in c:
            return {'id': c.get('Id', ''), 'case_number': c.get('CaseNumber', ''), 'subject': c.get('Subject', ''),
                    'status': c.get('Status', ''), 'ts_status': c.get('Trust_and_Safety_Status__c') or '', 'created_date': (c.get('CreatedDate') or '')[:10]}
        return c

    raw = json.load(open(path))
    if isinstance(raw, dict) and isinstance(raw.get('records'), (dict, list)):
        raw = raw['records']
    if isinstance(raw, list):
        raw = {(r.get('Id') or ''): r for r in raw if isinstance(r, dict)}
    out = {}
    for k, r in raw.items():
        if not isinstance(r, dict) or not k:
            continue
        r = dict(r)
        r.setdefault('Id', k if len(k) == 18 else r.get('Id', k))
        r['_future_dinners'] = [_norm_dinner(d) for d in (r.get('_future_dinners') or [])]
        r['_open_ts_cases'] = [_norm_case(c) for c in (r.get('_open_ts_cases') or [])]
        r['_grant_apps'] = [{'created': str(g.get('created') or g.get('CreatedDate') or '')[:10], 'status': g.get('status') or g.get('Application_Status__c') or '',
                             'approved': str(g.get('approved') or g.get('Date_Host_Approved__c') or '')[:10]}
                            for g in (r.get('_grant_apps') or []) if isinstance(g, dict)]
        out[k[:15]] = r
        if len(k) == 18:
            out[k] = r
        elif len(r.get('Id', '')) == 18:
            out[r['Id']] = r
    return out


def apply_longitudinal(d, adjustments):
    """Apply deep dive findings to the review JSON (2026-10-22, Pammie). The agent writes a SMALL adjustments file and runs this instead of
    writing the analysis up in chat: scores, tiers, the signal list, the score breakdown and a few card bullets are updated in the JSON and
    the summary and accumulator counts are recounted. Returns (rows, errors). Nothing is written by the caller if errors is non-empty.

    adjustments = {"hosts": [{"host": "<name, contact id or campaign id>",
                              "add_signals": [{"name": "...", "points": 3, "detail": "one line"}],   # points may be negative
                              "findings": ["plain bullet", ...],     # at most 4, 220 characters each; shown on the card
                              "counter": ["plain bullet"],           # optional, at most 2: what points the other way
                              "note": "one line, optional",
                              "replace": false}]}               # true to redo a host that was already applied
    """
    hosts = adjustments.get('hosts') if isinstance(adjustments, dict) else adjustments
    if not isinstance(hosts, list) or not hosts:
        return [], ['adjustments must be {"hosts": [...]} with at least one host']
    cases = d.get('cases', [])
    rows, errors = [], []
    plans = []
    for h in hosts:
        key = str(h.get('host', '')).strip()
        if not key:
            errors.append('a host entry has no "host"'); continue
        kl = key.lower()
        found = [c for c in cases if not c.get('is_cluster') and (
            (c.get('name') or '').lower() == kl or (c.get('contact_id') or '')[:15].lower() == kl[:15] and len(kl) >= 15
            or (c.get('campaign_id') or '').lower() == kl)]
        if len(found) != 1:
            names = ', '.join(sorted(c.get('name', '') for c in cases if not c.get('is_cluster')))[:240]
            errors.append(f'"{key}" matches {len(found)} cases (individual cases only). Cases in this file: {names}'); continue
        c = found[0]
        sigs = h.get('add_signals') or []
        for sg in sigs:
            pts = sg.get('points')
            if not isinstance(pts, int) or pts == 0 or abs(pts) > 10:
                errors.append(f'{key}: signal "{sg.get("name")}" needs integer points between -10 and 10, not 0'); 
            if not str(sg.get('name', '')).strip() or not str(sg.get('detail', '')).strip():
                errors.append(f'{key}: every signal needs a name and a one-line detail')
            if len(str(sg.get('detail', ''))) > 200:
                errors.append(f'{key}: detail for "{sg.get("name")}" is over 200 characters; shorten it')
        fnd, ctr = h.get('findings') or [], h.get('counter') or []
        if len(fnd) > 4 or any(len(str(x)) > 220 for x in fnd):
            errors.append(f'{key}: at most 4 findings of 220 characters each (the detail belongs in the case description, not the card)')
        if len(ctr) > 2 or any(len(str(x)) > 220 for x in ctr):
            errors.append(f'{key}: at most 2 counter points of 220 characters each')
        if c.get('longitudinal') and not h.get('replace'):
            errors.append(f'{key}: deep dive findings were already applied; set "replace": true to redo them')
        plans.append((c, h))
    if errors:
        return [], errors

    for c, h in plans:
        if c.get('longitudinal'):                       # redo: go back to the weekly state first
            c['signals'] = [x for x in c.get('signals', []) if not x.get('longitudinal')]
            for x in c['signals']:                      # undo any earlier removal (2026-11-05)
                if 'contribution_before_deep_dive' in x:
                    x['score_contribution'] = x.pop('contribution_before_deep_dive')
                    x.pop('deep_dive_removed', None)
            c['score'], c['tier'] = c['longitudinal']['score_before'], c['longitudinal']['tier_before']
            c['bullets'] = [b for b in c.get('bullets', []) if not b.startswith(('**Longitudinal','**Deep dive'))]
        before_score, before_tier = c.get('score', 0), c.get('tier')
        added = []
        merged = False
        for sg in h.get('add_signals') or []:
            pts = sg['points']
            _hit = next((x for x in c.get('signals', []) if pts < 0 and (x.get('name') or '').lower() == sg['name'].lower()
                         and (x.get('score_contribution') or 0) >= -pts), None)
            if _hit is not None:                        # a removal: reduce the signal that was scored instead of adding a negative line
                _hit.setdefault('contribution_before_deep_dive', _hit['score_contribution'])
                _hit['score_contribution'] += pts
                _hit['deep_dive_removed'] = sg['detail']
                added.append(f"{sg['name']} ({pts})")
                merged = True
                continue
            c.setdefault('signals', []).append({'name': sg['name'], 'triggered': True, 'weight': pts, 'observed': sg['detail'], 'desc': '',
                                                'threshold': 'Deep dive', 'threshold_met': True, 'score_contribution': pts, 'longitudinal': True})
            added.append(f"{sg['name']} ({'+' if pts > 0 else ''}{pts})")
        new_score = max(0, before_score + sum(sg['points'] for sg in (h.get('add_signals') or [])))
        new_tier = tier_from_score(new_score)
        below = new_tier is None
        if below:
            new_tier = before_tier                        # staff decide whether a case that fell to 0 should be dropped
        has_override = bool(c.get('tier_override'))
        c['score'] = new_score
        if not has_override:
            c['tier'] = new_tier
        bd = c.get('score_breakdown') or ''
        base = bd.rsplit(' = ', 1)[0] if ' = ' in bd else bd
        if merged:
            c['score_breakdown'] = ' + '.join(f"{x['name']} ({'+' if x['score_contribution'] > 0 else ''}{x['score_contribution']})"
                                              for x in c.get('signals', []) if x.get('score_contribution')) + f' = {new_score}'
        elif added:
            c['score_breakdown'] = (base + ' + ' if base else '') + ' + '.join(added) + f' = {new_score}'
        cs = c.get('collapsed_summary') or ''
        if cs.startswith(f'Score {before_score}'):
            c['collapsed_summary'] = f'Score {new_score}' + cs[len(f'Score {before_score}'):]
        c['longitudinal'] = {'applied': True, 'score_before': before_score, 'tier_before': before_tier, 'score_after': new_score,
                             'tier_after': c['tier'], 'signals': added, 'findings': list(h.get('findings') or []),
                             'counter': list(h.get('counter') or []), 'note': h.get('note', ''), 'below_warning': below}
        head = (f"**Deep dive data applied:** score {before_score} to {new_score}"
                + (f" ({', '.join(added)})" if added else " (no points added)")
                + (f"; {'staff override kept' if has_override else ''}" if has_override else '')
                + (f". {h['note']}" if h.get('note') else '.')
                + (" The score is now below Warning; staff decide whether to drop the case." if below else ''))
        extra = [f"**Deep dive:** {x}" for x in (h.get('findings') or [])] + [f"**Deep dive, points the other way:** {x}" for x in (h.get('counter') or [])]
        c['bullets'] = [c['bullets'][0]] + [head] + extra + c['bullets'][1:] if c.get('bullets') else [head] + extra
        rows.append({'host': c.get('name'), 'score': f'{before_score} to {new_score}', 'tier': ('unchanged' if c['tier'] == before_tier else f'{before_tier} to {c["tier"]}'),
                     'signals': added})
    for hh in d.get('longitudinal_request', {}).get('hosts', []):
        if any((c.get('name') or '') == hh.get('name') for c, _ in plans):
            hh['applied'] = True
    d.setdefault('run', {})['longitudinal_applied'] = sorted({c.get('name') for c in cases if c.get('longitudinal')})
    recount_ts_ui_data(d)
    return rows, []


def longitudinal_from_csv(csv_path, d):
    """Read the deep dive CSV (all non-Aborted dinners for the flagged hosts, pulled by hand from Salesforce) and work out the parts that
    are pure counting (2026-10-28, Pammie), so the agent does not do them by hand: the recycled bounced guest list (+3), plus a few plain metrics.
    Returns (adjustments, metrics, skipped). The adjustments follow the --apply-longitudinal format; the agent reviews them, adds findings and
    judgment calls, and applies them. Only individual cases already in the review JSON get an entry."""
    import difflib
    rows = list(csv.DictReader(open(csv_path, encoding='utf-8-sig')))
    camp_host, camp_date, camp_desc, camp_flag = {}, {}, {}, {}
    for r in rows:
        if r.get('Member Status') == 'Host':
            camp_host[r['Campaign ID']] = ((r.get('First Name', '') + ' ' + r.get('Last Name', '')).strip(), (r.get('Contact ID') or '')[:15])
            camp_date[r['Campaign ID']] = r.get('Start Date', '')
            camp_desc[r['Campaign ID']] = (r.get('Campaign Description') or '').strip()
            camp_flag[r['Campaign ID']] = (r.get('AI Not Pass Summary') or '').strip()
    def _email(r):
        return (r.get('Email') or r.get('Campaign Member Email') or '').strip().lower()
    per = collections.defaultdict(lambda: {'dinners': set(), 'emails': collections.defaultdict(set), 'bounced': set(), 'lead_rows': 0, 'lead_no_email': 0})
    for r in rows:
        if r.get('Member Status') == 'Host':
            per[camp_host[r['Campaign ID']][0]]['dinners'].add(r['Campaign ID'])
            continue
        h = camp_host.get(r.get('Campaign ID'))
        if not h:
            continue
        p = per[h[0]]
        e = _email(r)
        is_lead = (r.get('Contact ID') or '').startswith('00Q')
        if is_lead:
            p['lead_rows'] += 1
            if not e:
                p['lead_no_email'] += 1
        if not e:
            continue
        p['emails'][e].add(r['Campaign ID'])
        if (r.get('Mandrill Bounce Reason') or '').strip() or e in CONTACT_BOUNCES:
            p['bounced'].add(e)
    GI = ('bounce', 'sequential', 'hidden', 'unrecognized', 'suspicious guest', 'fake', 'plus-one')
    hosts, metrics, skipped = [], {}, []
    for name, p in per.items():
        recycled = sorted(e for e, cs in p['emails'].items() if len(cs) >= 2 and e in p['bounced'])
        ds = sorted(p['dinners'], key=lambda c: (datetime.strptime(camp_date[c], '%m/%d/%Y') if camp_date.get(c) else datetime.min))
        pairs = [(camp_desc[a], camp_desc[b]) for a, b in zip(ds, ds[1:]) if camp_desc.get(a) and camp_desc.get(b)]
        near = sum(1 for a, b in pairs if difflib.SequenceMatcher(None, a[:400], b[:400]).ratio() >= 0.9)
        metrics[name] = {'dinners': len(p['dinners']), 'distinct_guest_emails': len(p['emails']), 'bouncing_guest_emails': len(p['bounced']),
                         'recycled_bounced_emails': len(recycled), 'plus_one_rows': p['lead_rows'], 'plus_one_rows_without_email': p['lead_no_email'],
                         'consecutive_description_pairs': len(pairs), 'near_identical_pairs': near,
                         'dinners_with_review_flags': sum(1 for c in p['dinners'] if camp_flag.get(c)),
                         'dinners_with_copy_paste_flag': sum(1 for c in p['dinners'] if 'copy' in (camp_flag.get(c) or '').lower())}
        case = next((c for c in d.get('cases', []) if not c.get('is_cluster') and (
            (c.get('name') or '').lower() == name.lower()
            or (camp_host[next(iter(p['dinners']))][1] and (c.get('contact_id') or '')[:15] == camp_host[next(iter(p['dinners']))][1]))), None)
        if not case:
            skipped.append(name)
            continue
        has_gi = any((sg.get('score_contribution') or 0) > 0 and not sg.get('longitudinal') and any(k in (sg.get('name') or '').lower() for k in GI)
                     for sg in case.get('signals', []))
        entry = {'host': case.get('name'), 'add_signals': [], 'findings': [], 'counter': [], 'note': ''}
        _already = any(sg.get('name') == 'Recycled bounced guest list' and (sg.get('score_contribution') or 0) > 0 for sg in case.get('signals', []))
        if recycled and _already:
            entry['note'] = 'Recycled bounced guest list was already scored from the lookup history, so it is not added again.'
        elif recycled:
            n = len(recycled)
            entry['findings'].append(f"{n} guest address{'es' if n != 1 else ''} attended 2 or more of this host's dinners and now bounce (from the deep dive report).")
            if has_gi:
                entry['add_signals'].append({'name': 'Recycled bounced guest list', 'points': 3,
                                             'detail': f"{n} guest address{'es' if n != 1 else ''} at 2 or more dinners, all now bouncing (from the deep dive report)"})
            else:
                entry['note'] = 'Recycled bounced guest list found, but no other guest integrity signal this week, so it is not scored.'
        if p['lead_no_email']:
            metrics[name]['report_issue'] = f"{p['lead_no_email']} of {p['lead_rows']} plus-one rows have no email in this export, so they cannot be matched or counted"
        if entry['add_signals'] or entry['findings'] or entry['note']:
            hosts.append(entry)
    return {'hosts': hosts}, metrics, skipped


def _load_approved(path):
    """Approved hosts for the ban and DNN files: Contact IDs (15 or 18 characters) or emails, one per line
    or in any CSV column. Returns a set of 15-character Contact IDs and lowercased emails."""
    import re as _re
    toks = set()
    for t in _re.split(r'[\s,;]+', open(path, encoding='utf-8-sig').read()):
        t = t.strip().strip('"').strip("'")
        if not t:
            continue
        if '@' in t:
            toks.add(t.lower())
        elif _re.fullmatch(r'003[A-Za-z0-9]{12}([A-Za-z0-9]{3})?', t):
            toks.add(t[:15])
    return toks


def write_action_files(ts_ui_data, sf_results=None, approved=None, date_str=None):
    """Ban and DNN files (2026-10-21; pending file removed 2026-10-22). Ban = Suspension and above, DNN = Nourishment Pause and above,
    both from final tiers (tier_override wins over the script tier) and ONLY for hosts staff approved.
    approved=None (the first script run, before staff review): nothing is approved yet, so every
    Nourishment Pause+ host is listed on stderr as not included and no file is written.
    After review, rerun with --files-from <json> --approved <file> to write the upload files.
    Approval decides: an approved host goes in the files (once the deep dive data is in, staff approve as usual);
    an unapproved host held for a deep dive report is labelled that way in the stderr list."""
    import csv as csv_module
    sf_results = sf_results or {}
    date_str = date_str or REVIEW_DATE.strftime('%Y%m%d')
    held = {(h.get('email') or '').strip().lower()
            for h in (ts_ui_data.get('longitudinal_request') or {}).get('hosts', [])}
    ban_rows, dnn_rows, pending_rows = [], [], []
    seen = set()
    for case in ts_ui_data.get('cases', []):
        if case.get('dismissed'):
            continue                          # dismissed by staff: nothing goes in any file
        override = case.get('tier_override') or {}
        # The instructions record overrides as {"from_tier", "to_tier"}; accept the older "tier" key too (fixed 2026-10-22).
        tier = override.get('to_tier') or override.get('tier') or case.get('tier', '')
        # High-Nourishment coaching hosts are Warning tier but get Do Not Nourish, so they belong in the DNN file
        # (never the ban file) once staff approve them (fixed 2026-10-22).
        coaching_dnn = _is_coaching(case)
        hosts = case.get('cluster_hosts', []) if case.get('is_cluster') else [case]
        for h in hosts:
            if h.get('dismissed'):
                continue
            if case.get('is_cluster'):                       # a cluster can be split: each member follows its own final tier (2026-11-05)
                tier = _member_tier(case, h)
                coaching_dnn = _member_is_coaching(case, h)
            if tier not in ('warning_dnn', 'suspension', 'deactivation') and not coaching_dnn:
                continue
            email = (h.get('email') or '').strip()
            cid15 = (h.get('contact_id') or '')[:15]
            platform_id = h.get('platform_profile_id', '') or sf_results.get(
                h.get('contact_id', ''), {}).get('Platform_Profile_ID__c', '')
            key = email.lower() or cid15
            if not key or key in seen:
                continue
            seen.add(key)
            row = {'Profile ID': platform_id, 'Email': email}
            is_approved = approved is not None and bool({email.lower(), cid15} & approved)
            if not is_approved:
                reason = 'Held for deep dive report' if email.lower() in held else 'Awaiting staff approval'
                pending_rows.append({**row, 'Tier': tier, 'Reason': reason})
                continue
            if not email or not platform_id:
                # Never upload a row without both values; surface it instead of dropping it silently.
                pending_rows.append({**row, 'Tier': tier, 'Reason': 'Approved, but missing Profile ID or email: look up Platform_Profile_ID__c'})
                continue
            dnn_rows.append(row)
            if tier in ('suspension', 'deactivation'):
                ban_rows.append(row)

    def _write(name, rows, fields):
        fname = _out(f'{name}_{date_str}.csv')
        with open(fname, 'w', newline='') as f:
            w = csv_module.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
        return fname

    if ban_rows:
        print(f"[T&S] Ban CSV ({len(ban_rows)} hosts): {_write('ts_ban', ban_rows, ['Profile ID', 'Email'])}", file=sys.stderr)
    if dnn_rows:
        print(f"[T&S] DNN CSV ({len(dnn_rows)} hosts): {_write('ts_dnn', dnn_rows, ['Profile ID', 'Email'])}", file=sys.stderr)
    # No pending file (2026-10-22): hosts left out of the upload files are only listed here, for the agent to mention in chat.
    for r in pending_rows:
        print(f"[T&S] Not in the upload files: {r['Email'] or '(no email)'} ({r['Tier']}): {r['Reason']}", file=sys.stderr)
    return ban_rows, dnn_rows, pending_rows


def run_state_cli(argv):
    """Run checkpoint file (2026-11-12, Pammie). Lets a paused run resume without re-reading the instructions or redoing Pass 1.
    Writes ts_run_state_YYYYMMDD.json in the output directory. It never touches scoring or the review JSON.
      --run-state set PHASE [key=value ...]   mark PHASE done and store facts (values may be JSON, for example holds_done=true)
      --run-state show                         print the resume summary: phases done, next phase, stored facts"""
    PHASES = ['start', 'pass1', 'scoring_queries', 'pass2', 'holds', 'checkpoint', 'lookup_part2', 'host_checks',
              'review_file', 'complete']   # host checks run before the review file (2026-11-19, Pammie); lookup-only part 2 runs after the holds and before the host checks, so staff see one finished review file (2026-12-10, Pammie)
    i = argv.index('--run-state')
    args = [a for a in argv[i + 1:] if not a.startswith('--out-dir')]
    if '--out-dir' in argv:
        _od = argv.index('--out-dir') + 1
        args = [a for a in args if a != argv[_od]]
    mode = args[0] if args else 'show'
    path = _out(f'ts_run_state_{REVIEW_DATE.strftime("%Y%m%d")}.json')
    state = json.load(open(path)) if os.path.exists(path) else {'run_date': REVIEW_DATE.strftime('%Y-%m-%d'), 'phases_done': [], 'facts': {}}
    if mode == 'set':
        if len(args) < 2:
            print('Usage: --run-state set PHASE [key=value ...]', file=sys.stderr)
            return 1
        phase = args[1]
        if phase not in PHASES:
            print(f'[T&S] Unknown phase {phase!r}. Phases: {", ".join(PHASES)}', file=sys.stderr)
            return 1
        if phase not in state['phases_done']:
            state['phases_done'].append(phase)
        for kv in args[2:]:
            if '=' not in kv:
                continue
            k, v = kv.split('=', 1)
            try:
                v = json.loads(v)
            except ValueError:
                pass
            state['facts'][k] = v
        state['updated'] = datetime.now().strftime('%Y-%m-%d %H:%M')
        json.dump(state, open(path, 'w'), indent=2)
    elif mode != 'show':
        print('Usage: --run-state set PHASE [key=value ...] | --run-state show', file=sys.stderr)
        return 1
    _last = max([PHASES.index(p) for p in state['phases_done'] if p in PHASES], default=-1)
    nxt = PHASES[_last + 1] if _last + 1 < len(PHASES) else None
    print(f"[T&S] Run state {state['run_date']}: done = {', '.join(state['phases_done']) or 'nothing yet'}; next = {nxt or 'all phases done'}")
    for k, v in state['facts'].items():
        print(f'    {k}: {v}')
    print(f'[T&S] State file: {path}')
    return 0


if __name__ == '__main__':
    import os

    if '--device-accounts' in sys.argv:   # account counts per device from Salesforce (2026-11-05)
        load_device_accounts(sys.argv[sys.argv.index('--device-accounts') + 1])
    if '--lookup-history' in sys.argv:    # recycled bounced guest history for gated high-confidence hosts (2026-11-04)
        load_lookup_history(sys.argv[sys.argv.index('--lookup-history') + 1])
    if '--out-dir' in sys.argv:           # diagnostics: everything this run writes goes to DIR (2026-10-29)
        OUT_DIR = sys.argv[sys.argv.index('--out-dir') + 1]
        print(f"[T&S] Output directory: {OUT_DIR}", file=sys.stderr)

    if '--run-state' in sys.argv:         # checkpoint file for resuming a paused run (2026-11-12)
        sys.exit(run_state_cli(sys.argv))

    if len(sys.argv) < 2:
        print("Usage: python3 ts_weekly_run.py <combined_csv_path> [--no-sf] [--wednesday]", file=sys.stderr)
        print("       Combined CSV contains both Contact and Lead guest rows.", file=sys.stderr)
        print("       Legacy two-file mode: python3 ts_weekly_run.py <contact_csv> <lead_csv> [--no-sf] [--wednesday]", file=sys.stderr)
        print("       --wednesday: pre-Nourishment gate run -- only scores Ready to Nourish campaigns, surfaces Nourishment Pause and above only", file=sys.stderr)
        sys.exit(1)

    if '--longitudinal' in sys.argv:
        # python3 ts_weekly_run.py --longitudinal longitudinal.csv ts_ui_data_YYYYMMDD.json
        _i = sys.argv.index('--longitudinal')
        _lc, _jp = sys.argv[_i + 1], sys.argv[_i + 2]
        _d = json.load(open(_jp))
        _adj, _met, _skip = longitudinal_from_csv(_lc, _d)
        _ds = REVIEW_DATE.strftime('%Y%m%d')
        json.dump(_adj, open('/home/claude/longitudinal_adjustments_auto.json', 'w'), indent=2)
        json.dump(_met, open(f'/home/claude/longitudinal_metrics_{_ds}.json', 'w'), indent=2)
        print("Deep dive counting done. Review /home/claude/longitudinal_adjustments_auto.json, add your findings and any judgment signals, then run --apply-longitudinal. Do not write the analysis up in chat.")
        for _h in _adj['hosts']:
            _pts = sum(sg['points'] for sg in _h['add_signals'])
            print(f"  {_h['host']}: {'+' + str(_pts) + ' (' + ', '.join(sg['name'] for sg in _h['add_signals']) + ')' if _pts else 'no points added'}" + (f" | {_h['note']}" if _h['note'] else ''))
        for _n, _m in _met.items():
            print(f"  Descriptions for {_n}: {_m['near_identical_pairs']} near-identical pairs of {_m['consecutive_description_pairs']}, "
                  f"copy-paste review flag on {_m['dinners_with_copy_paste_flag']} of {_m['dinners']} dinners ({_m['dinners_with_review_flags']} with any review flag)")
        for _n, _m in _met.items():
            if _m.get('report_issue'):
                print(f"  Report issue for {_n}: {_m['report_issue']}")
        if _skip:
            print(f"  Not in this run's cases, left out: {', '.join(_skip)}")
        sys.exit(0)

    if '--apply-longitudinal' in sys.argv:
        # After the deep dive report is analysed: python3 ts_weekly_run.py --apply-longitudinal ts_ui_data_YYYYMMDD.json adjustments.json
        _i = sys.argv.index('--apply-longitudinal')
        _jp, _ap = sys.argv[_i + 1], sys.argv[_i + 2]
        _d = json.load(open(_jp))
        _rows, _errs = apply_longitudinal(_d, json.load(open(_ap)))
        if _errs:
            print("[T&S] Nothing was changed. Fix these and rerun:", file=sys.stderr)
            for _e in _errs:
                print(f"  - {_e}", file=sys.stderr)
            sys.exit(2)
        json.dump(_d, open(_jp, 'w'), indent=2)
        print(f"Deep dive findings applied to {_jp}. Do not present the file again unless Pammie asks, and do not write the analysis up in chat.")
        for _r in _rows:
            print(f"  {_r['host']}: score {_r['score']}, tier {_r['tier']}" + (f" ({'; '.join(_r['signals'])})" if _r['signals'] else ''))
        sys.exit(0)

    if '--recount' in sys.argv:
        # After staff decisions: recompute the summary and accumulator row counts from final tiers (tier_override applied).
        _rp = sys.argv[sys.argv.index('--recount') + 1]
        _rd = json.load(open(_rp))
        _b, _a = recount_ts_ui_data(_rd)
        json.dump(_rd, open(_rp, 'w'), indent=2)
        print(json.dumps({'file': _rp, 'before': _b, 'after': _a, 'overridden': _rd['run'].get('counts_recounted_for_overrides', []),
                          'suspension_last_names': _rd['accumulator_row'].get('suspension_last_names', [])}, indent=2))
        sys.exit(0)

    if '--files-from' in sys.argv:
        # After staff review: build the ban and DNN files from the run's JSON and the approved list.
        _jp = sys.argv[sys.argv.index('--files-from') + 1]
        _ap = sys.argv[sys.argv.index('--approved') + 1] if '--approved' in sys.argv else None
        _d = json.load(open(_jp))
        _ds = (os.path.basename(_jp).split('_')[-1].split('.')[0]) if _jp.endswith('.json') else None
        write_action_files(_d, approved=_load_approved(_ap) if _ap else None, date_str=_ds)
        sys.exit(0)

    csv_path = sys.argv[1]
    lead_path = None
    skip_sf = '--no-sf' in sys.argv
    wednesday_mode = '--wednesday' in sys.argv

    if wednesday_mode:
        print("[T&S] Wednesday pre-Nourishment mode -- filtering to Ready to Nourish campaigns, Nourishment Pause and above only", file=sys.stderr)

    # Legacy: second positional arg (not a flag) is a separate Lead CSV
    if len(sys.argv) >= 3 and not sys.argv[2].startswith('--'):
        lead_path = sys.argv[2]
        print(f"[T&S] Legacy two-file mode: Contact={csv_path}, Lead={lead_path}", file=sys.stderr)
    else:
        print(f"[T&S] Single combined CSV mode: {csv_path}", file=sys.stderr)

    # Pass 1
    if '--contact-bounces' in sys.argv:
        load_contact_bounces(sys.argv[sys.argv.index('--contact-bounces') + 1])
    pass1_output = run(csv_path, lead_path, wednesday_mode=wednesday_mode)

    if '--pass2-queries' in sys.argv:
        # Print the queries Pass 2 needs and stop. Run the queries through the Salesforce MCP connector, save the results as one
        # JSON file ({contact_id: record}), then rerun the script with --sf-results <file>.
        _qs = pass2_queries(pass1_output, skip_lookups='--contact-bounces' in sys.argv)
        _qf = _out(f'pass2_queries_{REVIEW_DATE.strftime("%Y%m%d")}.json')
        json.dump(_qs, open(_qf, 'w'), indent=2)
        print(f"[T&S] {len(_qs)} Pass 2 queries written to {_qf}", file=sys.stderr)
        _lk = (pass1_output.get('lookup_hosts') or {})
        print(f"[T&S] Lookup-only hosts (read only: no score, case, referral or longitudinal request): {len(_lk.get('union_ids', []))} "
              f"({', '.join(f'{k.replace(chr(95), chr(32))} {v}' for k, v in (_lk.get('counts') or {}).items())})", file=sys.stderr)
        print("```pass2_queries")
        print(json.dumps(_qs, indent=2))
        print("```")
        sys.exit(0)

    # Pass 2
    sf_results = {}
    if '--sf-results' in sys.argv:
        # Pass 2 results supplied as a file (2026-10-22): when the agent ran the Salesforce queries through the MCP connector, it
        # saves them as JSON ({contact_id: record}) and passes the file here instead of hand-writing a build script.
        sf_results = load_sf_results(sys.argv[sys.argv.index('--sf-results') + 1])
        _flagged = {cid: d for cid, d in pass1_output.get('campaigns', {}).items()}
        _missing = [d.get('host_name', cid) for cid, d in _flagged.items()
                    if (d.get('host_id_15') or '')[:15] not in sf_results]
        print(f"[T&S] Pass 2 results file: {len(set(id(v) for v in sf_results.values()))} host records loaded", file=sys.stderr)
        if _missing:
            print(f"[T&S] WARNING: no Pass 2 record for {len(_missing)} flagged host(s): {', '.join(_missing[:12])}", file=sys.stderr)
    elif not skip_sf:
        sf = connect_salesforce()
        if sf:
            sf_results = run_pass2(pass1_output, sf)
        else:
            print("[T&S] Skipping Pass 2 -- no Salesforce connection", file=sys.stderr)
    else:
        print("[T&S] Skipping Pass 2 (--no-sf flag)", file=sys.stderr)

    # Build final JSON
    campaigns, _ = parse_csv(csv_path, lead_path)
    ts_ui_data = build_ts_ui_data(pass1_output, sf_results, campaigns, wednesday_mode=wednesday_mode)
    ts_ui_data = add_agent_layer(ts_ui_data, pass1_output)

    # Save and print
    fname = _out(f'ts_ui_data_{REVIEW_DATE.strftime("%Y%m%d")}.json')
    if os.path.exists(fname) and '--force' not in sys.argv:
        try:
            _existing = json.load(open(fname))
        except Exception:
            _existing = {}
        if _has_staff_work(_existing):
            print(f"[T&S] REFUSING to overwrite {fname}: it holds staff overrides, dismissals or deep dive findings. "
                  f"Run diagnostics with --out-dir /home/claude/scratch, or add --force to rebuild it on purpose.", file=sys.stderr)
            sys.exit(2)
    with open(fname, 'w') as f:
        json.dump(ts_ui_data, f, indent=2)
    print(f"[T&S] Final JSON saved to {fname}", file=sys.stderr)

    # No ban, DNN or pending file on the first run (2026-10-22): nothing is approved yet. Build them once, after every case
    # is approved or actioned: python3 ts_weekly_run.py --files-from ts_ui_data_YYYYMMDD.json --approved approved.txt
    print("[T&S] Ban and DNN files are not written on the first run. After staff approve cases, run --files-from once.", file=sys.stderr)

    # Deep dive request: comma-separated host emails for the Salesforce deep dive report filter
    _lg = ts_ui_data.get('longitudinal_request', {})
    if _lg.get('count'):
        date_str = REVIEW_DATE.strftime('%Y%m%d')   # fixed 2026-10-22: was undefined after the pending-file removal
        lg_fname = f'/home/claude/ts_longitudinal_emails_{date_str}.txt'
        with open(lg_fname, 'w') as f:
            f.write(_lg['emails_csv'] + '\n')
        print(f"[T&S] DEEP DIVE DATA REQUESTED for {_lg['count']} Nourishment Pause host(s): {lg_fname}", file=sys.stderr)
        print(f"[T&S] Host emails (comma separated): {_lg['emails_csv']}", file=sys.stderr)

    # Print the ts_ui_data block for the agent to output
    print("\n```ts_ui_data")
    print(json.dumps(ts_ui_data, indent=2))
    print("```")
