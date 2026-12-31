#!/usr/bin/env python3
"""Fixed read-only Mona probes; publish bounded metrics for shared alerting."""
import datetime as dt
import json
import math
import os
import re
import stat
from pathlib import Path
import subprocess
import tempfile
import time
import urllib.request

METRICS = Path('/var/lib/harmonic-beacon/metrics/platform-observer.prom')
ENDPOINTS = {
    'live': 'https://live.harmonicbeacon.com/api/health/ready',
    'account': 'https://account.harmonicbeacon.com/api/account/health/ready',
    'listen': 'https://listen.harmonicbeacon.com/api/health/ready',
}
BACKUPS = {
    'live': ('/mnt/beacon-data/backups/platform/live', 'periodic-live-[0-9]*.dump.age'),
    'account': ('/mnt/beacon-data/backups/platform/account', 'periodic-account-[0-9]*.dump.age'),
    'analytics': ('/mnt/beacon-data/backups/analytics/postgres', '*.dump.age'),
    'commerce-authority': ('/mnt/beacon-data/backups/pmp-myth/encrypted', '*.tar.zst.age'),
}
UNITS = {
    'analytics': 'hb-analytics-monitor.service',
    'commerce-authority': 'pmp-myth-monitor.service',
}
# Operator declaration, one service per line. It only counts while every timer
# below is stopped, so resuming the service resumes its monitoring by itself.
HIBERNATED = Path('/etc/harmonic-beacon/hibernated-services')
HIBERNATION_TIMERS = {
    'commerce-authority': ('pmp-myth-monitor.timer', 'pmp-myth-backup.timer'),
}
EVENT_SQL = """BEGIN READ ONLY;
SET LOCAL statement_timeout = '3000ms';
SELECT json_build_object(
 'overdue',count(*) FILTER (WHERE status='SCHEDULED' AND scheduled_at<now() AND scheduled_at>=now()-interval '24 hours' AND public_access AND is_published AND NOT is_test),
 'historical',count(*) FILTER (WHERE status='SCHEDULED' AND scheduled_at<now()-interval '24 hours' AND public_access AND is_published AND NOT is_test),
 'next',coalesce(extract(epoch FROM min(scheduled_at) FILTER (WHERE status='SCHEDULED' AND scheduled_at>=now() AND public_access AND is_published AND NOT is_test)),0),
 'live',count(*) FILTER (WHERE status='LIVE' AND NOT is_test))
FROM scheduled_sessions;
COMMIT;
"""


def command(args, input=None):
    result = subprocess.run(args, input=input, text=True, capture_output=True,
                            timeout=8, check=True,
                            env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'DOCKER_CONFIG': '/nonexistent', 'TZ': 'UTC', 'LC_ALL': 'C'})
    if len(result.stdout) > 65536:
        raise ValueError('oversized probe output')
    return result.stdout


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_health(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(url, timeout=5) as response:
        body = response.read(65537)
        if len(body) > 65536 or response.status != 200:
            return 0
        value = json.loads(body)
        return int(value.get('status') in ('ok', 'healthy', 'ready'))


def backup_time(directory, pattern):
    path = Path(directory)
    if not Path('/mnt/beacon-data').is_mount() or path.is_symlink():
        raise ValueError('backup storage unavailable')
    # Timestamp is artifact freshness only; not a claim of successful restore.
    entries = list(path.iterdir())  # Permission errors must not become an empty backup set.
    if len(entries) > 10000:
        raise ValueError('unbounded backup directory')
    times = [f.stat().st_mtime for f in entries
             if f.match(pattern) and not f.is_symlink() and f.is_file() and f.stat().st_size > 0]
    return max(times, default=0)


def unit_health(unit):
    raw = command(['/usr/bin/systemctl', 'show', unit,
                   '--property=LoadState,ActiveState,Result,ExecMainStatus,ExecMainExitTimestamp'])
    fields = dict(line.split('=', 1) for line in raw.splitlines() if '=' in line)
    if fields.get('ActiveState') in ('activating', 'deactivating', 'reloading'):
        # systemd clears the exit record when a oneshot run starts. A run in
        # progress is not a failure; the caller keeps the last completed result.
        return None
    stamp = fields.get('ExecMainExitTimestamp', '')
    if (not stamp and fields.get('LoadState') == 'loaded' and fields.get('ActiveState') == 'inactive'
            and fields.get('Result') == 'success'):
        # A host reboot erases the exit record. Not having run since boot is not
        # a failure; the retained timestamp still ages into the staleness alert.
        return None
    observed = dt.datetime.strptime(stamp, '%a %Y-%m-%d %H:%M:%S %Z').replace(tzinfo=dt.timezone.utc).timestamp()
    return int(fields.get('LoadState') == 'loaded' and fields.get('Result') == 'success'
               and fields.get('ExecMainStatus') == '0'), observed


def hibernated(service):
    """True only for a declared pause whose timers are verifiably stopped."""
    try:
        info = HIBERNATED.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or info.st_size > 4096:
            return False
        if service not in HIBERNATED.read_text().split():
            return False
        for timer in HIBERNATION_TIMERS[service]:
            raw = command(['/usr/bin/systemctl', 'show', timer, '--property=LoadState,ActiveState'])
            fields = dict(line.split('=', 1) for line in raw.splitlines() if '=' in line)
            if fields.get('LoadState') != 'loaded' or fields.get('ActiveState') != 'inactive':
                return False
        return True
    except Exception:
        return False


def event_state():
    identity = command(['/usr/bin/docker', 'inspect', 'beacon-postgres', '--format',
                        '{{index .Config.Labels "com.docker.compose.project"}}:{{index .Config.Labels "com.docker.compose.service"}}'])
    if identity.strip() != 'app:postgres':
        raise ValueError('unexpected Live database target')
    raw = command(['/usr/bin/docker', 'exec', '-i', 'beacon-postgres', 'sh', '-c',
                   'exec psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'], EVENT_SQL)
    result = json.loads(raw)
    if set(result) != {'overdue', 'historical', 'next', 'live'} or any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
        for v in result.values()
    ):
        raise ValueError('invalid aggregate event probe')
    return result


def previous_values():
    """Last published samples, used only while a probed unit is mid-run."""
    try:
        if METRICS.is_symlink() or METRICS.stat().st_size > 65536:
            return {}
        pairs = (line.rsplit(' ', 1) for line in METRICS.read_text().splitlines() if ' ' in line)
        return {key: float(value) for key, value in pairs}
    except (OSError, ValueError):
        return {}


def completed_unit(unit, previous, service, up_name, stamp_name=None):
    """Unit health; an in-progress or not-yet-run unit reuses the last observation.

    A run that never completes still ages its retained timestamp into the
    staleness alert, so a hung monitor remains visible.
    """
    try:
        result = unit_health(unit)
        if result is not None:
            return result
        healthy = previous[f'beacon_platform_{up_name}{{service="{service}"}}']
        observed = previous[f'beacon_platform_{stamp_name}{{service="{service}"}}'] if stamp_name else 0
        if healthy not in (0, 1) or not math.isfinite(observed) or observed < 0:
            return 0, 0
        return int(healthy), observed
    except Exception:
        return 0, 0


def collect():
    values = []
    previous = previous_values()
    def metric(name, service, value):
        values.append(f'beacon_platform_{name}{{service="{service}"}} {value}')
    for service, url in ENDPOINTS.items():
        try:
            healthy = http_health(url)
        except Exception:
            healthy = 0
        metric('health_up', service, healthy)
    paused = {service for service in HIBERNATION_TIMERS if hibernated(service)}
    for service in HIBERNATION_TIMERS:
        metric('hibernated', service, int(service in paused))
    for service, (directory, pattern) in BACKUPS.items():
        try:
            observed = backup_time(directory, pattern)
            available = 1
        except Exception:
            observed, available = 0, 0
        metric('backup_probe_up', service, available)
        if service not in paused:
            metric('backup_artifact_timestamp_seconds', service, observed)
    for service, unit in {'live': 'harmonic-beacon-periodic-backups.service',
                          'account': 'harmonic-beacon-periodic-backups.service',
                          'analytics': 'hb-analytics-backup.service',
                          'commerce-authority': 'pmp-myth-backup.service'}.items():
        if service in paused:
            continue  # Neither healthy nor failed: only the hibernated metric speaks.
        healthy, _ = completed_unit(unit, previous, service, 'backup_job_up')
        metric('backup_job_up', service, healthy)
    for service, unit in UNITS.items():
        if service in paused:
            continue
        healthy, observed = completed_unit(unit, previous, service, 'monitor_up', 'monitor_timestamp_seconds')
        metric('monitor_up', service, healthy)
        metric('monitor_timestamp_seconds', service, observed)
    try:
        events = event_state()
        metric('event_probe_up', 'live', 1)
        for key, value in events.items():
            metric('events_' + key, 'live', value)
    except Exception:
        metric('event_probe_up', 'live', 0)
    try:
        certificates = list(Path('/etc/letsencrypt/live').glob('*/cert.pem'))
        if not 1 <= len(certificates) <= 64:
            raise ValueError('bounded nonempty certificate inventory required')
        certificate_values = []
        for certificate in certificates:
            domain = certificate.parent.name
            if not re.fullmatch(r'[a-z0-9.-]{1,253}', domain):
                raise ValueError('safe certificate name required')
            expiry = command(['/usr/bin/openssl', 'x509', '-in', str(certificate),
                              '-noout', '-enddate']).strip().removeprefix('notAfter=')
            stamp = dt.datetime.strptime(expiry, '%b %d %H:%M:%S %Y %Z').replace(tzinfo=dt.timezone.utc).timestamp()
            certificate_values.append(f'beacon_platform_tls_not_after_seconds{{domain="{domain}"}} {stamp}')
        values.extend(certificate_values)
        metric('tls_probe_up', 'tls', 1)
    except Exception:
        metric('tls_probe_up', 'tls', 0)
    healthy, observed = completed_unit('certbot.service', previous, 'tls', 'tls_renewal_up', 'tls_renewal_timestamp_seconds')
    metric('tls_renewal_up', 'tls', healthy)
    metric('tls_renewal_timestamp_seconds', 'tls', observed)
    values.append(f'beacon_platform_observer_timestamp_seconds {time.time()}')
    return '\n'.join(values) + '\n'


def publish(text):
    if METRICS.is_symlink() or METRICS.parent.is_symlink():
        raise ValueError('unsafe metrics path')
    fd, name = tempfile.mkstemp(prefix='.platform-observer-', dir=METRICS.parent)
    try:
        with os.fdopen(fd, 'w') as target:
            target.write(text)
            target.flush()
            os.fsync(target.fileno())
            os.fchmod(target.fileno(), 0o644)
        os.replace(name, METRICS)
    finally:
        Path(name).unlink(missing_ok=True)


if __name__ == '__main__':
    import sys
    if len(sys.argv) != 1:
        raise SystemExit('No command-line arguments supported')
    publish(collect())
