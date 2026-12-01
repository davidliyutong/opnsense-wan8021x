#!/usr/local/bin/python3

"""
    Copyright (c) 2026 yutong.li
    All rights reserved.

    Redistribution and use in source and binary forms, with or without
    modification, are permitted provided that the following conditions are met:

    1. Redistributions of source code must retain the above copyright notice,
     this list of conditions and the following disclaimer.

    2. Redistributions in binary form must reproduce the above copyright
     notice, this list of conditions and the following disclaimer in the
     documentation and/or other materials provided with the distribution.

    THIS SOFTWARE IS PROVIDED ``AS IS'' AND ANY EXPRESS OR IMPLIED WARRANTIES,
    INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY
    AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE
    AUTHOR BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY,
    OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
    SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
    INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
    CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
    ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
    POSSIBILITY OF SUCH DAMAGE.

    --------------------------------------------------------------------------------------
    Supervisor for wired 802.1X supplicants.

    For every entry in supplicants.json (written by setup.php) it runs one
    wpa_supplicant with the wired driver, restarts it when it exits, and
    follows its control interface to keep a status file for the GUI.

    The FreeBSD wired driver does not notice link changes: after a cable
    pull the switch resets the port to unauthorized while the supplicant still
    believes it is authenticated. Link state is therefore followed through
    "route -n monitor" and a link up triggers a re-authentication, which is
    retried until the supplicant accepts it.

    Manual re-authentication requests (ctl.py) arrive on DAEMON_SOCK and take
    the same path.
"""

import ipaddress
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import syslog
import threading
import time

# nothing may be written next to the packaged files, it would survive package removal
sys.dont_write_bytecode = True
from wan8021x_lib import CTRL_DIR, DAEMON_SOCK, INDEX_FILE, STATUS_FILE, CtrlClient, parse_status  # noqa: E402

WPA_SUPPLICANT = '/usr/local/sbin/wpa_supplicant'
IFCONFIG = '/sbin/ifconfig'
PING = '/sbin/ping'
DHCP_REFRESH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'refresh_dhcp.php')
DHCP_TIMEOUT = 30
DHCP_INTERVAL = 30
RESTART_DELAY = 5
ATTACH_RETRY = 1
ATTACH_TIMEOUT = 2
# Requests to a supplicant block the shared loop, keep them short. One that stops
# answering on its control interface for HUNG_TIMEOUT is killed and restarted.
CTRL_TIMEOUT = 1
HUNG_TIMEOUT = 10
# Periodic non-blocking STATUS probes catch a supplicant that hangs after
# authenticating and synchronize missed EAP state transitions.
PROBE_INTERVAL = 15
PROBE_TIMEOUT = 2
PROBE_FAILURES = 2
# Bounded ifconfig queries reconcile link state and IP addresses when route -n monitor
# hangs or drops routing socket events.
LINK_QUERY_TIMEOUT = 2
LINK_CHECK_INTERVAL = 15
MONITOR_GRACE = 2
# Connectivity watchdog: periodically ping a configured target IP and re-authenticate
# if no reply arrives for watchdog_timeout seconds (default 3600).
WATCHDOG_PING_INTERVAL = 60
WATCHDOG_PING_TIMEOUT = 5
# After an EAPOL-Start, start over when the exchange has not begun (lost Start, common at
# link up) or not finished (lost frame mid-way) in time, instead of waiting for
# wpa_supplicant's own 30s startPeriod/authPeriod. Doubled per consecutive attempt up to
# EAP_TIMEOUT_SCALE times, so a port without an authenticator is not hammered.
EAP_START_TIMEOUT = 10
EAP_RESULT_TIMEOUT = 20
EAP_TIMEOUT_SCALE = 6
# Capped backoff for transient timeout failures (CTRL-EVENT-EAP-TIMEOUT-FAILURE*);
# permanent credential and certificate errors are not retried here.
FAILED_RETRY_BASE = 20
FAILED_RETRY_MAX = 300
# Abort so FreeBSD daemon(8) restarts us if the shared event loop ever stalls.
LOOP_WATCHDOG_INTERVAL = 5
LOOP_WATCHDOG_TIMEOUT = 30

# "add/repl iface iface#2 vtnet1 admin UP oper DOWN mtu 1500"
IFACE_EVENT = re.compile(r'\biface#\d+\s+(\S+)\s+admin\s+(\S+)\s+oper\s+(\S+)')
CTRL_EVENT = re.compile(r'^<\d>(\S+)\s*(.*)$')


def parse_ifconfig(output):
    """Return (link_up, ipv4, ipv6) from FreeBSD ifconfig output."""
    match = re.search(r'^\s*status: (.+)$', output, re.M)
    link = None if match is None else match.group(1).strip() == 'active'
    ipv4 = None
    ipv6 = None
    for line in output.splitlines():
        if ipv4 is None:
            m = re.match(r'^\s*inet (\S+)', line)
            if m:
                try:
                    addr = ipaddress.IPv4Address(m.group(1))
                except ValueError:
                    addr = None
                if addr is not None and not addr.is_link_local and not addr.is_loopback:
                    ipv4 = str(addr)
        if ipv6 is None:
            m = re.match(r'^\s*inet6 (\S+)(.*)$', line)
            if m and 'tentative' not in m.group(2) and 'duplicated' not in m.group(2):
                try:
                    addr = ipaddress.IPv6Address(m.group(1).split('%', 1)[0])
                except ValueError:
                    addr = None
                if addr is not None and not addr.is_link_local and not addr.is_loopback:
                    ipv6 = str(addr)
    return link, ipv4, ipv6


def _kill_and_wait(proc, timeout=1):
    proc.kill()
    try:
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        return False
    return True


def log(priority, message):
    syslog.syslog(priority, message)


def guarded(sup, func, *args):
    """Run a per-interface step; an error on one interface must not stop the others."""
    try:
        return func(*args)
    except Exception as e:
        log(syslog.LOG_ERR, '%s: %s failed: %s' % (sup.interface, func.__name__, e))
        return None


class Supplicant:
    def __init__(self, entry, debug):
        self.interface = entry['interface']
        self.description = entry.get('description', '')
        self.device = entry['device']
        self.config = entry['config']
        self.debug = debug
        self.proc = None
        self.ctrl = CtrlClient(self.device)
        self.attached_before = False
        # deadlines on the monotonic clock, a wall clock step must not delay recovery
        self.next_start = 0
        self.next_attach = 0
        self.next_reauth = 0
        self.attach_sent = 0
        self.detached_at = None
        self.probe_sock = None
        self.probe_local = None
        self.probe_sent = 0
        self.next_probe = 0
        self.probe_failures = 0
        self.reauth_pending = None
        self.kicked_at = 0
        self.eap_started = False
        self.retries = 0
        self.failure_kind = None
        self.failed_retries = 0
        self.next_failed_retry = 0
        self.link = None
        self.ipv4 = None
        self.ipv6 = None
        self.has_ipv4 = bool(entry.get('has_ipv4', False))
        self.has_ipv6 = bool(entry.get('has_ipv6', False))
        self.link_proc = None
        self.link_buf = b''
        self.link_eof = False
        self.link_started = 0
        self.next_link_check = 0
        self.state = 'starting'
        self.last_error = ''
        self.last_event = ''
        self.authenticated_at = None
        # Authorization can remain in place while the EAP/UI state is authenticating.
        self.port_authorized = False
        self.dhcp_pending = False
        self.dhcp_proc = None
        self.dhcp_started = 0
        self.next_dhcp = 0
        target = (entry.get('watchdog_target') or '').strip()
        try:
            self.watchdog_ip = ipaddress.ip_address(target) if target else None
        except ValueError:
            log(syslog.LOG_ERR, '%s: ignoring invalid watchdog target %r' % (self.interface, target))
            self.watchdog_ip = None
        self.watchdog_target = str(self.watchdog_ip) if self.watchdog_ip is not None else ''
        try:
            timeout = int(entry.get('watchdog_timeout') or 0)
        except (TypeError, ValueError):
            timeout = 0
        self.watchdog_timeout = timeout if self.watchdog_target and timeout > 0 else 0
        self.watchdog_interval = (
            min(WATCHDOG_PING_INTERVAL, max(5, self.watchdog_timeout // 3))
            if self.watchdog_timeout > 0 else 0
        )
        self.watchdog_proc = None
        self.watchdog_started = 0
        self.watchdog_fed_at = None
        self.next_watchdog_ping = 0

    def device_exists(self):
        try:
            socket.if_nametoindex(self.device)
            return True
        except OSError:
            return False

    def link_state(self):
        """True/False from the media status, None when unknown or the query times out."""
        try:
            proc = subprocess.Popen([IFCONFIG, self.device], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
        except OSError as e:
            log(syslog.LOG_WARNING, '%s: link state query failed: %s' % (self.interface, e))
            return None
        try:
            out, _ = proc.communicate(timeout=LINK_QUERY_TIMEOUT)
        except subprocess.TimeoutExpired:
            log(syslog.LOG_WARNING, '%s: link state query timed out after %ds' % (self.interface, LINK_QUERY_TIMEOUT))
            _kill_and_wait(proc)
            if proc.stdout is not None:
                proc.stdout.close()
            return None
        link, self.ipv4, self.ipv6 = parse_ifconfig(out)
        return link

    def start(self):
        # back off before anything can fail, a broken start must not spin
        now = time.monotonic()
        self.next_start = now + RESTART_DELAY
        self.port_authorized = False
        self.failure_kind = None
        self.close_probe()
        self.stop_link_check()
        self.stop_watchdog()
        if not self.device_exists():
            self.set_state('waiting', 'device %s does not exist' % self.device)
            return
        self.link = self.link_state()
        self.next_link_check = now + LINK_CHECK_INTERVAL
        args = [WPA_SUPPLICANT, '-D', 'wired', '-i', self.device, '-c', self.config]
        if self.debug:
            args.append('-d')
        log(syslog.LOG_NOTICE, '%s: starting supplicant on %s' % (self.interface, self.device))
        self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        os.set_blocking(self.proc.stdout.fileno(), False)
        self.set_state('authenticating' if self.link is not False else 'link down')
        self.kicked()
        # the control socket shows up shortly, check() attaches without blocking the loop
        self.next_attach = 0
        self.detached_at = now
        self.probe_failures = 0

    def kicked(self):
        """An EAPOL-Start went out (start or re-authentication), wait for the exchange."""
        self.kicked_at = time.monotonic()
        self.eap_started = False

    def close_probe(self):
        CtrlClient.close_request(self.probe_sock, self.probe_local)
        self.probe_sock = None
        self.probe_local = None

    def stop_link_check(self):
        if self.link_proc is not None:
            if self.link_proc.poll() is None:
                _kill_and_wait(self.link_proc)
            if self.link_proc.stdout is not None:
                self.link_proc.stdout.close()
            self.link_proc = None
            self.link_buf = b''
            self.link_eof = False

    def stop_watchdog(self):
        if self.watchdog_proc is not None:
            if self.watchdog_proc.poll() is None:
                self.watchdog_proc.terminate()
                try:
                    self.watchdog_proc.wait(1)
                except subprocess.TimeoutExpired:
                    _kill_and_wait(self.watchdog_proc)
            self.watchdog_proc = None

    def stop(self, kill=False):
        """kill: for a hung (e.g. stopped) process, which would not act on SIGTERM."""
        self.port_authorized = False
        self.close_probe()
        self.stop_link_check()
        self.stop_watchdog()
        self.ctrl.close()
        if self.proc is not None:
            if self.proc.poll() is None:
                if not kill:
                    self.proc.terminate()
                    try:
                        self.proc.wait(5)
                    except subprocess.TimeoutExpired:
                        kill = True
                if kill and not _kill_and_wait(self.proc, timeout=2):
                    log(syslog.LOG_ERR, '%s: supplicant %d did not exit after SIGKILL'
                        % (self.interface, self.proc.pid))
            if self.proc.stdout is not None:
                self.proc.stdout.close()
        self.proc = None

    def restart(self, reason, kill=False):
        log(syslog.LOG_ERR if kill else syslog.LOG_NOTICE, '%s: restarting supplicant (%s)' % (self.interface, reason))
        self.stop(kill)
        self.start()

    def set_state(self, state, error=None):
        if error is not None:
            self.last_error = error
        # a known link loss outranks results that were still on their way
        if self.link is False and state not in ('link down', 'stopped', 'waiting'):
            return
        self.state = state

    def awaiting_attach(self):
        return self.proc is not None and not self.ctrl.attached

    def awaiting_io(self):
        return self.awaiting_attach() or self.probe_sock is not None or self.link_proc is not None

    def attach(self):
        """(Re)connect to the control interface; on_ctrl() takes the reply."""
        try:
            self.ctrl.attach()
        except OSError:
            self.next_attach = time.monotonic() + ATTACH_RETRY
            return
        self.attach_sent = time.monotonic()

    def on_attached(self):
        """Catch up on what was missed while detached."""
        self.detached_at = None
        self.probe_failures = 0
        self.next_probe = time.monotonic() + PROBE_INTERVAL
        if self.attached_before:
            log(syslog.LOG_NOTICE, '%s: control interface reattached' % self.interface)
        self.attached_before = True
        try:
            self.sync_status()
        except OSError as e:
            self.lost('status request failed: %s' % e)
            return
        if self.reauth_pending:
            self.reauthenticate(self.reauth_pending)

    def lost(self, reason):
        """The control interface stopped answering, reattach (check() restarts a hung supplicant)."""
        log(syslog.LOG_WARNING, '%s: %s' % (self.interface, reason))
        self.close_probe()
        self.probe_failures = 0
        self.ctrl.close()
        now = time.monotonic()
        self.next_attach = now + ATTACH_RETRY
        if self.detached_at is None:
            self.detached_at = now

    def apply_status(self, text):
        status = parse_status(text)
        if status.get('suppPortStatus') == 'Unauthorized':
            self.port_authorized = False
        if status.get('EAP state') == 'SUCCESS' and status.get('suppPortStatus') == 'Authorized':
            if self.link is not False:
                self.authentication_succeeded()
        elif status.get('EAP state') == 'FAILURE':
            self.port_authorized = False
            if self.state != 'failed' or not self.failure_kind:
                self.failure_kind = 'rejected'
            self.set_state('failed', self.last_error or 'authentication rejected (check identity and password)')
        elif self.state == 'authenticated':
            self.kicked()
            self.set_state('authenticating')

    def sync_status(self):
        """Events sent while detached are lost, take the current EAP state instead."""
        self.apply_status(self.ctrl.command('STATUS', CTRL_TIMEOUT))

    def start_probe(self, now):
        self.close_probe()
        try:
            self.probe_sock, self.probe_local = self.ctrl.request('STATUS')
        except OSError as e:
            self.probe_failed(now, e)
            return
        self.probe_sent = now

    def probe_failed(self, now, reason):
        self.probe_failures += 1
        if self.probe_failures >= PROBE_FAILURES:
            self.lost('control interface not responding (%s)' % reason)
        else:
            self.next_probe = now + ATTACH_RETRY

    def on_probe(self):
        if self.probe_sock is None:
            return
        now = time.monotonic()
        try:
            reply = self.probe_sock.recv(16384).decode(errors='replace')
        except BlockingIOError:
            return
        except OSError as e:
            self.close_probe()
            self.probe_failed(now, e)
            return
        self.close_probe()
        if not reply or reply.startswith('FAIL'):
            self.probe_failed(now, reply.strip() or 'empty reply')
            return
        self.probe_failures = 0
        self.next_probe = now + PROBE_INTERVAL
        self.apply_status(reply)

    def authentication_succeeded(self):
        """Refresh DHCP on a new authorization, preserving leases through normal re-authentication."""
        was_authenticated = self.state == 'authenticated'
        was_authorized = self.port_authorized
        self.retries = 0
        self.failed_retries = 0
        self.failure_kind = None
        self.set_state('authenticated', '')
        if self.state != 'authenticated':
            return  # a known link loss outranks a late success
        self.port_authorized = True
        if not was_authenticated:
            self.authenticated_at = int(time.time())
            self.watchdog_fed_at = time.monotonic()
        if not was_authorized:
            self.dhcp_pending = True

    def stop_dhcp(self, force=False):
        """Let the DHCP restart finish on shutdown, so core is not left without a client."""
        if self.dhcp_proc is not None:
            if self.dhcp_proc.poll() is None:
                if not force:
                    remaining = max(0, DHCP_TIMEOUT - (time.monotonic() - self.dhcp_started))
                    try:
                        self.dhcp_proc.wait(remaining)
                    except subprocess.TimeoutExpired:
                        force = True
                if force:
                    self.dhcp_proc.terminate()
                    try:
                        self.dhcp_proc.wait(2)
                    except subprocess.TimeoutExpired:
                        _kill_and_wait(self.dhcp_proc)
            self.dhcp_proc = None

    def check_dhcp(self, now):
        """Keep DHCP work off the shared authentication/link event loop."""
        if self.dhcp_proc is not None:
            result = self.dhcp_proc.poll()
            if result is None and now - self.dhcp_started < DHCP_TIMEOUT:
                return
            if result is None:
                self.stop_dhcp(force=True)
                result = 'timed out'
            else:
                self.dhcp_proc = None
            if result != 0:
                log(syslog.LOG_ERR, '%s: DHCP refresh failed (%s), retrying' % (self.interface, result))
                self.dhcp_pending = True
                self.next_dhcp = max(self.next_dhcp, now + RESTART_DELAY)
            else:
                self.next_link_check = min(self.next_link_check, now)
        if not self.dhcp_pending or self.state != 'authenticated' or self.link is False or now < self.next_dhcp:
            return
        # Consume only this request: another success while the helper runs queues
        # the next one, which must survive completion of the current helper.
        self.next_dhcp = now + RESTART_DELAY
        try:
            self.dhcp_proc = subprocess.Popen([DHCP_REFRESH, self.interface, self.device],
                                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                              stderr=subprocess.DEVNULL)
        except OSError as e:
            log(syslog.LOG_ERR, '%s: cannot start DHCP refresh: %s' % (self.interface, e))
            return
        self.dhcp_pending = False
        self.dhcp_started = now
        self.next_dhcp = now + DHCP_INTERVAL

    def reauthenticate(self, reason):
        """Start a new 802.1X exchange; kept pending and retried until it went out.
        Returns '' once it did, else why not (for manual requests).

        REAUTHENTICATE only acts in the AUTHENTICATED PAE state (eapol_sm_request_reauth),
        anywhere else (CONNECTING, AUTHENTICATING, HELD) the supplicant is restarted,
        which begins with an EAPOL-Start."""
        self.reauth_pending = reason
        if not self.ctrl.attached:
            # check() attaches and then sends it
            return 'supplicant control interface not attached, re-authentication queued'
        try:
            pae = parse_status(self.ctrl.command('STATUS', CTRL_TIMEOUT)).get('Supplicant PAE state')
            if pae != 'AUTHENTICATED':
                self.reauth_pending = None
                self.restart('%s, PAE state %s' % (reason, pae or 'not reported'))
                return ''
            accepted = self.ctrl.command('REAUTHENTICATE', CTRL_TIMEOUT).startswith('OK')
        except OSError as e:
            self.lost('re-authentication request failed: %s' % e)
            return 'supplicant not responding (%s), re-authentication queued' % e
        if not accepted:
            self.next_reauth = time.monotonic() + ATTACH_RETRY
            return 'supplicant refused the request, retrying'
        log(syslog.LOG_NOTICE, '%s: re-authenticating (%s)' % (self.interface, reason))
        self.reauth_pending = None
        self.set_state('authenticating')
        self.kicked()
        return ''

    def retry(self, reason):
        """The exchange did not progress in time: unless it actually completed, start over."""
        try:
            self.sync_status()
        except OSError as e:
            self.lost('status request failed: %s' % e)
            return
        if self.state == 'authenticating':
            self.retries += 1
            self.reauthenticate(reason)

    def failed_retry_delay(self):
        return min(FAILED_RETRY_BASE * (2 ** self.failed_retries), FAILED_RETRY_MAX)

    def retry_failed(self, now, reason):
        """Retry a transient timeout failure after backoff unless it already recovered."""
        try:
            self.sync_status()
        except OSError as e:
            self.lost('status request failed: %s' % e)
            return
        if self.state == 'failed' and self.failure_kind == 'timeout':
            self.failed_retries += 1
            self.next_failed_retry = now + self.failed_retry_delay()
            self.reauthenticate(reason)

    def fds(self):
        result = []
        if self.proc is not None:
            result.append(self.proc.stdout)
        if self.ctrl.sock is not None:
            result.append(self.ctrl.sock)
        if self.probe_sock is not None:
            result.append(self.probe_sock)
        if self.link_proc is not None and self.link_proc.stdout is not None and not self.link_eof:
            result.append(self.link_proc.stdout)
        return result

    def on_output(self):
        data = self.proc.stdout.read()
        if data:
            for line in data.decode(errors='replace').splitlines():
                if line.strip():
                    # most supplicant messages already carry the interface name
                    if not line.startswith(self.device + ':'):
                        line = '%s: %s' % (self.device, line)
                    log(syslog.LOG_INFO, line)

    def on_link_output(self):
        if self.link_proc is None or self.link_proc.stdout is None:
            return
        data = self.link_proc.stdout.read()
        if data is None:
            return
        if data == b'':
            self.link_eof = True
        else:
            self.link_buf += data

    def check_link(self, now):
        """Low-frequency non-blocking link/IP check; returns True if the cached link disagreed."""
        if self.link_proc is not None:
            self.on_link_output()
            result = self.link_proc.poll()
            if result is None:
                if now - self.link_started >= LINK_QUERY_TIMEOUT:
                    log(syslog.LOG_WARNING, '%s: periodic link query timed out after %ds'
                        % (self.interface, LINK_QUERY_TIMEOUT))
                    self.stop_link_check()
                    self.next_link_check = now + LINK_CHECK_INTERVAL
                return False
            self.on_link_output()
            out = self.link_buf.decode(errors='replace')
            self.stop_link_check()
            self.next_link_check = now + LINK_CHECK_INTERVAL
            if result != 0:
                return False
            old_ip = (self.ipv4, self.ipv6)
            up, self.ipv4, self.ipv6 = parse_ifconfig(out)
            if self.watchdog_timeout and (self.ipv4, self.ipv6) != old_ip and (self.ipv4 or self.ipv6):
                self.next_watchdog_ping = min(self.next_watchdog_ping, now)
            if up is None:
                return False
            mismatch = self.link is not None and up != self.link
            if up != self.link:
                if mismatch:
                    log(syslog.LOG_WARNING, '%s: link state mismatch (cached %s, actual %s)'
                        % (self.interface, self.link, up))
                self.on_link(up)
            return mismatch
        if self.proc is None or now < self.next_link_check:
            return False
        self.next_link_check = now + LINK_CHECK_INTERVAL
        try:
            self.link_proc = subprocess.Popen([IFCONFIG, self.device], stdout=subprocess.PIPE,
                                              stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            os.set_blocking(self.link_proc.stdout.fileno(), False)
        except OSError as e:
            log(syslog.LOG_WARNING, '%s: cannot start link query: %s' % (self.interface, e))
            self.stop_link_check()
            return False
        self.link_buf = b''
        self.link_eof = False
        self.link_started = now
        return False

    def watchdog_command(self):
        """Build a ping command bound to this interface when it owns an IP address.
        Returns None when the interface expects an IP of that family but has none yet."""
        if self.watchdog_ip is None:
            return None
        if self.watchdog_ip.version == 4:
            if self.ipv4:
                return [PING, '-4', '-n', '-c', '1', '-t', '2', '-S', self.ipv4, self.watchdog_target]
            if self.has_ipv4:
                return None
            return [PING, '-4', '-n', '-c', '1', '-t', '2', self.watchdog_target]
        if self.watchdog_ip.is_link_local:
            return [PING, '-6', '-n', '-c', '1', '-t', '2', '-I', self.device, self.watchdog_target]
        if self.ipv6:
            return [PING, '-6', '-n', '-c', '1', '-t', '2', '-S', self.ipv6, self.watchdog_target]
        if self.has_ipv6:
            return None
        return [PING, '-6', '-n', '-c', '1', '-t', '2', self.watchdog_target]

    def check_watchdog(self, now):
        """Feed the connectivity watchdog by pinging watchdog_target; re-authenticate if
        unfed for watchdog_timeout seconds."""
        if not self.watchdog_timeout:
            return
        if self.watchdog_proc is not None:
            result = self.watchdog_proc.poll()
            if result is None:
                if now - self.watchdog_started < WATCHDOG_PING_TIMEOUT:
                    return
                self.stop_watchdog()
                result = -1
            else:
                self.watchdog_proc = None
            if result == 0:
                self.watchdog_fed_at = now
        permanent_failure = self.state == 'failed' and self.failure_kind in ('cert', 'credentials')
        if self.proc is None or self.link is False or self.state not in ('authenticated', 'failed') or permanent_failure:
            self.watchdog_fed_at = now
            return
        if self.watchdog_fed_at is None:
            self.watchdog_fed_at = now
        if now - self.watchdog_fed_at >= self.watchdog_timeout:
            log(syslog.LOG_WARNING, '%s: watchdog timed out (%ds without reaching %s), re-authenticating'
                % (self.interface, self.watchdog_timeout, self.watchdog_target))
            self.watchdog_fed_at = now
            self.next_watchdog_ping = now + self.watchdog_interval
            self.port_authorized = False
            self.retries = 0
            self.failed_retries = 0
            self.failure_kind = None
            self.reauthenticate('watchdog timeout')
            return
        if self.watchdog_proc is None and now >= self.next_watchdog_ping:
            self.next_watchdog_ping = now + self.watchdog_interval
            cmd = self.watchdog_command()
            if cmd is None:
                return
            try:
                self.watchdog_proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as e:
                log(syslog.LOG_ERR, '%s: cannot start watchdog ping: %s' % (self.interface, e))
                return
            self.watchdog_started = now

    def on_ctrl(self):
        try:
            # on_attached() may restart the supplicant, which closes the socket
            while self.ctrl.sock is not None:
                msg = self.ctrl.sock.recv(4096).decode(errors='replace')
                if self.ctrl.attached:
                    self.probe_failures = 0
                    self.on_event(msg)
                elif msg.startswith('OK'):
                    self.ctrl.attached = True
                    self.on_attached()
                else:
                    raise OSError('ATTACH refused')
        except BlockingIOError:
            pass
        except OSError as e:
            self.lost('control interface lost: %s' % e)

    def on_event(self, msg):
        match = CTRL_EVENT.match(msg)
        if not match:
            return
        event, args = match.groups()
        self.last_event = event
        if event == 'CTRL-EVENT-EAP-STARTED':
            # also the start of an exchange the authenticator began (periodic re-authentication),
            # time it from here and not from whatever was kicked last
            self.failure_kind = None
            self.kicked_at = time.monotonic()
            self.eap_started = True
            self.set_state('authenticating')
        elif event == 'CTRL-EVENT-EAP-SUCCESS':
            self.authentication_succeeded()
            log(syslog.LOG_NOTICE, '%s: authentication succeeded' % self.interface)
        elif event == 'CTRL-EVENT-EAP-FAILURE':
            self.port_authorized = False
            if self.state != 'failed' or not self.last_error:
                self.last_error = 'authentication rejected (check identity and password)'
            if self.state != 'failed' or not self.failure_kind:
                self.failure_kind = 'rejected'
            self.set_state('failed')
            log(syslog.LOG_ERR, '%s: authentication failed: %s' % (self.interface, self.last_error))
        elif event == 'CTRL-EVENT-EAP-TLS-CERT-ERROR':
            self.port_authorized = False
            self.failure_kind = 'cert'
            err = re.search(r"err='([^']*)'", args)
            self.set_state('failed', 'server certificate rejected: %s' % (err.group(1) if err else args))
        elif event == 'CTRL-EVENT-EAP-TIMEOUT-FAILURE' or event == 'CTRL-EVENT-EAP-TIMEOUT-FAILURE2':
            self.port_authorized = False
            self.failure_kind = 'timeout'
            self.next_failed_retry = time.monotonic() + self.failed_retry_delay()
            self.set_state('failed', 'authentication timed out')
        elif event == 'CTRL-EVENT-DISCONNECTED':
            self.port_authorized = False
            self.kicked()
            self.set_state('authenticating')
        elif event.startswith('CTRL-REQ-'):
            # the supplicant waits for interactive input that will never come
            self.port_authorized = False
            self.failure_kind = 'credentials'
            field = event[len('CTRL-REQ-'):].split('-')[0].lower()
            self.set_state('failed', 'credentials incomplete: %s missing' % field)
            log(syslog.LOG_ERR, '%s: %s' % (self.interface, self.last_error))

    def on_link(self, up):
        if up and self.link is False:
            self.link = True
            self.retries = 0
            self.failed_retries = 0
            self.failure_kind = None
            self.watchdog_fed_at = time.monotonic()
            self.set_state('authenticating')
            self.reauthenticate('link up')
        elif not up and self.link is not False:
            self.link = False
            self.port_authorized = False
            log(syslog.LOG_NOTICE, '%s: link down' % self.interface)
            self.set_state('link down')
        elif up:
            self.link = True

    def resync_link(self):
        """Link events may have been missed (the monitor restarted): a down is taken as is, an up
        re-authenticates, the link may have gone down and up in between."""
        if self.proc is None:
            return  # start() reads the link state itself
        up = self.link_state()
        self.next_link_check = time.monotonic() + LINK_CHECK_INTERVAL
        if up is None:
            return
        if not up or self.link is False:
            self.on_link(up)
        else:
            self.port_authorized = False  # a full down/up may have been missed
            self.reauthenticate('link events may have been missed')

    def check(self, now):
        """Restart an exited supplicant, reattach a lost control interface, probe health,
        and retry stalled or timed-out authentication (now: monotonic)."""
        if self.proc is not None and self.proc.poll() is not None:
            self.on_output()
            log(syslog.LOG_ERR, '%s: supplicant exited with %d' % (self.interface, self.proc.returncode))
            self.ctrl.close()
            self.close_probe()
            self.stop_link_check()
            self.stop_watchdog()
            if self.proc.stdout is not None:
                self.proc.stdout.close()
            self.proc = None
            self.port_authorized = False
            self.set_state('stopped', 'supplicant exited unexpectedly')
            self.next_start = now + RESTART_DELAY
        if self.proc is None:
            if now >= self.next_start:
                self.start()
            return
        if not self.ctrl.attached:
            if now - self.detached_at >= HUNG_TIMEOUT:
                self.restart('not responding for %ds' % HUNG_TIMEOUT, kill=True)
            elif self.ctrl.sock is None:
                if now >= self.next_attach:
                    self.attach()
            elif now - self.attach_sent >= ATTACH_TIMEOUT:
                self.ctrl.close()
                self.next_attach = now + ATTACH_RETRY
            return
        if self.probe_sock is not None and now - self.probe_sent >= PROBE_TIMEOUT:
            self.close_probe()
            self.probe_failed(now, 'timed out')
            if not self.ctrl.attached:
                return
        if self.reauth_pending and now >= self.next_reauth:
            self.reauthenticate(self.reauth_pending)
        elif self.state == 'authenticating' and self.link is not False:
            scale = min(2 ** self.retries, EAP_TIMEOUT_SCALE)
            if not self.eap_started and now - self.kicked_at >= EAP_START_TIMEOUT * scale:
                self.retry('no answer to EAPOL-Start')
            elif now - self.kicked_at >= EAP_RESULT_TIMEOUT * scale:
                self.retry('EAP exchange stalled')
        elif self.state == 'failed' and self.failure_kind == 'timeout' and self.link is not False:
            if now >= self.next_failed_retry:
                self.retry_failed(now, 'authentication timed out')
        if self.proc is not None and self.ctrl.attached and self.probe_sock is None and now >= self.next_probe:
            self.start_probe(now)

    def status(self):
        return {
            'interface': self.interface,
            'description': self.description,
            'device': self.device,
            'state': self.state,
            'link': self.link,
            'last_error': self.last_error,
            'last_event': self.last_event,
            'authenticated_at': self.authenticated_at,
            'pid': self.proc.pid if self.proc is not None else None,
        }


class Daemon:
    def __init__(self, index):
        debug = index.get('debug', False)
        self.supplicants = {s['device']: Supplicant(s, debug) for s in index.get('supplicants', [])}
        self.monitor = None
        self.control = None
        self.running = True
        self.last_status = None
        self.status_error = None
        self.next_monitor = 0
        self.monitor_started = False
        self.monitor_suspect_at = None
        self.heartbeat = time.monotonic()
        self.watchdog_stop = threading.Event()
        self.watchdog_thread = None

    def start_monitor(self):
        """(Re)start following link state; after a gap the cached link states are resynced."""
        self.next_monitor = time.monotonic() + RESTART_DELAY
        self.monitor_suspect_at = None
        try:
            self.monitor = subprocess.Popen(['/sbin/route', '-n', 'monitor'], stdout=subprocess.PIPE,
                                            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            log(syslog.LOG_ERR, 'cannot start the link monitor: %s' % e)
            return
        os.set_blocking(self.monitor.stdout.fileno(), False)
        self.monitor_buf = b''
        if self.monitor_started:
            log(syslog.LOG_WARNING, 'link monitor restarted')
            for sup in self.supplicants.values():
                guarded(sup, sup.resync_link)
        self.monitor_started = True

    def stop_monitor(self, kill=False):
        if self.monitor is not None:
            if self.monitor.poll() is None:
                if not kill:
                    self.monitor.terminate()
                    try:
                        self.monitor.wait(2)
                    except subprocess.TimeoutExpired:
                        kill = True
                if kill:
                    _kill_and_wait(self.monitor)
            if self.monitor.stdout is not None:
                self.monitor.stdout.close()
            self.monitor = None

    def drop_monitor(self):
        """Reap an exited monitor; its pipe would keep select() returning."""
        if self.monitor is not None and self.monitor.poll() is not None:
            if self.monitor.stdout is not None:
                self.monitor.stdout.close()
            self.monitor = None

    def on_monitor(self):
        data = self.monitor.stdout.read()
        if data is None:
            return
        if data == b'':
            self.stop_monitor(kill=True)
            return
        self.monitor_buf += data
        *lines, self.monitor_buf = self.monitor_buf.split(b'\n')
        for line in lines:
            match = IFACE_EVENT.search(line.decode(errors='replace'))
            if not match:
                continue
            device, _admin, oper = match.groups()
            sup = self.supplicants.get(device)
            if sup is not None:
                self.monitor_suspect_at = None
                guarded(sup, sup.on_link, oper == 'UP')

    def start_control(self):
        if os.path.exists(DAEMON_SOCK):
            os.unlink(DAEMON_SOCK)
        self.control = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.control.bind(DAEMON_SOCK)
        os.chmod(DAEMON_SOCK, 0o600)
        self.control.setblocking(False)

    def on_control(self):
        """'PING' or 'REAUTHENTICATE <interface>' from ctl.py."""
        try:
            data, addr = self.control.recvfrom(4096)
        except OSError:
            return
        cmd, _sep, interface = data.decode(errors='replace').strip().partition(' ')
        sup = next((s for s in self.supplicants.values() if s.interface == interface), None)
        if cmd == 'PING':
            reply = 'PONG'
        elif cmd != 'REAUTHENTICATE':
            reply = 'unknown command'
        elif sup is None:
            reply = 'unknown interface'
        elif sup.link is False:
            reply = 'failed: link is down, authentication starts when it comes back'
        else:
            sup.retries = 0
            sup.failed_retries = 0
            sup.failure_kind = None
            error = guarded(sup, sup.reauthenticate, 'requested')
            reply = 'OK' if error == '' else 'failed: %s' % (error or 'internal error, see the log')
        if addr:
            try:
                self.control.sendto(reply.encode(), addr)
            except OSError:
                pass  # the client gave up waiting

    def write_status(self):
        """Only the GUI depends on it: a failure is logged and retried, authentication goes on."""
        status = [s.status() for s in self.supplicants.values()]
        if status != self.last_status:
            tmp = STATUS_FILE + '.tmp'
            try:
                with open(tmp, 'w') as f:
                    json.dump(status, f)
                os.rename(tmp, STATUS_FILE)
            except OSError as e:
                if str(e) != self.status_error:
                    log(syslog.LOG_ERR, 'cannot write the status file: %s' % e)
                    self.status_error = str(e)
                return
            if self.status_error is not None:
                log(syslog.LOG_NOTICE, 'status file written again')
                self.status_error = None
            self.last_status = status

    def watchdog_check(self, now):
        """Return True when the shared event loop has stalled past LOOP_WATCHDOG_TIMEOUT."""
        return now - self.heartbeat >= LOOP_WATCHDOG_TIMEOUT

    def _watchdog_abort(self):
        """Kill managed child processes and abort so FreeBSD daemon(8) restarts us cleanly."""
        try:
            log(syslog.LOG_CRIT, 'event loop stalled for %ds, aborting for supervisor restart' % LOOP_WATCHDOG_TIMEOUT)
        except Exception:
            pass
        pids = []
        if self.monitor is not None and self.monitor.poll() is None:
            pids.append(self.monitor.pid)
        for sup in list(self.supplicants.values()):
            for proc in (sup.proc, sup.link_proc, sup.watchdog_proc):
                if proc is not None and proc.poll() is None:
                    pids.append(proc.pid)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        for path in (DAEMON_SOCK, STATUS_FILE):
            try:
                os.unlink(path)
            except OSError:
                pass
        os._exit(1)

    def _watchdog_loop(self):
        while not self.watchdog_stop.wait(LOOP_WATCHDOG_INTERVAL):
            if self.watchdog_check(time.monotonic()):
                self._watchdog_abort()

    def stop(self, *_args):
        self.running = False

    def run(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        self.heartbeat = time.monotonic()
        self.watchdog_thread = threading.Thread(target=self._watchdog_loop, name='watchdog', daemon=True)
        self.watchdog_thread.start()
        try:
            # before the supplicants read their link state, so no change falls in between
            self.start_monitor()
            self.start_control()
            for sup in self.supplicants.values():
                self.heartbeat = time.monotonic()
                guarded(sup, sup.start)
            self.loop()
        finally:
            self.watchdog_stop.set()
            # never leave supplicants behind: a restarted daemon would race them for the device
            for sup in self.supplicants.values():
                guarded(sup, sup.stop)
                guarded(sup, sup.stop_dhcp)
            self.stop_monitor()
            if self.control is not None:
                self.control.close()
                if os.path.exists(DAEMON_SOCK):
                    os.unlink(DAEMON_SOCK)
            if os.path.exists(STATUS_FILE):
                os.unlink(STATUS_FILE)

    def loop(self):
        while self.running:
            self.heartbeat = time.monotonic()
            self.drop_monitor()
            if self.monitor is None and time.monotonic() >= self.next_monitor:
                self.start_monitor()
            fds = {self.control: None}
            if self.monitor is not None:
                fds[self.monitor.stdout] = None
            for sup in self.supplicants.values():
                for fd in sup.fds():
                    fds[fd] = sup
            # poll briefly while a control attach, status probe, or link query is in flight
            timeout = 0.2 if any(s.awaiting_io() for s in self.supplicants.values()) else 2
            try:
                readable, _, _ = select.select(list(fds), [], [], timeout)
            except InterruptedError:
                continue
            self.heartbeat = time.monotonic()
            for fd in readable:
                sup = fds[fd]
                if fd is self.control:
                    self.on_control()
                elif sup is None:
                    if self.monitor is not None and fd is self.monitor.stdout:
                        try:
                            self.on_monitor()
                        except OSError as e:
                            log(syslog.LOG_ERR, 'link monitor failed: %s' % e)
                            self.stop_monitor(kill=True)
                elif sup.proc is not None and fd is sup.proc.stdout:
                    guarded(sup, sup.on_output)
                elif sup.probe_sock is not None and fd is sup.probe_sock:
                    guarded(sup, sup.on_probe)
                elif sup.link_proc is not None and fd is sup.link_proc.stdout:
                    guarded(sup, sup.on_link_output)
                elif sup.ctrl.sock is not None and fd is sup.ctrl.sock:
                    guarded(sup, sup.on_ctrl)
            now = time.monotonic()
            for sup in self.supplicants.values():
                guarded(sup, sup.check, now)
                if guarded(sup, sup.check_link, now) and self.monitor is not None and self.monitor_suspect_at is None:
                    self.monitor_suspect_at = now
                guarded(sup, sup.check_dhcp, now)
                guarded(sup, sup.check_watchdog, now)
            if self.monitor is not None and self.monitor_suspect_at is not None and now - self.monitor_suspect_at >= MONITOR_GRACE:
                log(syslog.LOG_ERR, 'link monitor missed a link change, restarting')
                self.stop_monitor(kill=True)
                self.monitor_suspect_at = None
                self.next_monitor = 0
            self.write_status()


def main():
    syslog.openlog('wan8021x', syslog.LOG_PID, syslog.LOG_DAEMON)
    os.makedirs(CTRL_DIR, mode=0o700, exist_ok=True)
    try:
        with open(INDEX_FILE) as f:
            index = json.load(f)
    except (OSError, ValueError) as e:
        log(syslog.LOG_ERR, 'cannot read configuration: %s' % e)
        return 1
    if not index.get('supplicants'):
        # stay up for the service supervisor, there is just nothing to do
        log(syslog.LOG_NOTICE, 'no supplicant configured')
        signal.signal(signal.SIGTERM, lambda *_args: sys.exit(0))
        while True:
            signal.pause()
    Daemon(index).run()
    return 0


if __name__ == '__main__':
    sys.exit(main())
