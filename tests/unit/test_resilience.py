"""Unit tests for supervisor liveness probes, link reconciliation, failed-state
backoff, bounded external queries, event-loop watchdog, and ping watchdog."""
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "net/wan8021x/src/opnsense/scripts/OPNsense/Wan8021x"))
import wan8021xd as daemon  # noqa: E402


def make_sup(entry=None):
    base = {"interface": "wan", "device": "vtnet1", "config": "unused"}
    if entry:
        base.update(entry)
    sup = daemon.Supplicant(base, False)
    sup.proc = MagicMock()
    sup.proc.pid = 1234
    sup.proc.poll.return_value = None
    sup.proc.stdout = MagicMock()
    sup.ctrl.attached = True
    sup.link = True
    return sup


class ControlProbeTest(unittest.TestCase):
    def setUp(self):
        logging = patch.object(daemon, "log")
        logging.start()
        self.addCleanup(logging.stop)

    def test_authenticated_supplicant_probes_and_recovers_after_consecutive_timeouts(self):
        sup = make_sup()
        sup.on_event("<3>CTRL-EVENT-EAP-SUCCESS")
        sup.next_probe = 100 + daemon.PROBE_INTERVAL
        socks = [MagicMock(), MagicMock()]
        sup.ctrl.request = MagicMock(side_effect=[(socks[0], ""), (socks[1], "")])
        sup.ctrl.close = MagicMock(side_effect=lambda: setattr(sup.ctrl, "attached", False))
        sup.restart = MagicMock()

        now = 100.0
        sup.check(now + daemon.PROBE_INTERVAL - 1)
        sup.ctrl.request.assert_not_called()

        # First probe starts at PROBE_INTERVAL and times out after PROBE_TIMEOUT without detaching yet
        t1 = now + daemon.PROBE_INTERVAL
        sup.check(t1)
        self.assertIs(sup.probe_sock, socks[0])
        sup.check(t1 + daemon.PROBE_TIMEOUT)
        self.assertIsNone(sup.probe_sock)
        self.assertTrue(sup.ctrl.attached)
        self.assertEqual(sup.probe_failures, 1)

        # Second probe fails -> lost() detaches control interface
        t2 = t1 + daemon.PROBE_TIMEOUT + daemon.ATTACH_RETRY
        sup.check(t2)
        self.assertIs(sup.probe_sock, socks[1])
        with patch.object(daemon.time, "monotonic", return_value=t2 + daemon.PROBE_TIMEOUT):
            sup.check(t2 + daemon.PROBE_TIMEOUT)
        self.assertFalse(sup.ctrl.attached)
        self.assertEqual(sup.detached_at, t2 + daemon.PROBE_TIMEOUT)

        # After HUNG_TIMEOUT while detached, the hung supplicant is killed and restarted
        sup.check(sup.detached_at + daemon.HUNG_TIMEOUT)
        sup.restart.assert_called_once_with("not responding for %ds" % daemon.HUNG_TIMEOUT, kill=True)

    def test_single_probe_timeout_recovers_without_detaching(self):
        sup = make_sup()
        sup.on_event("<3>CTRL-EVENT-EAP-SUCCESS")
        sup.next_probe = 100.0
        sock1, sock2 = MagicMock(), MagicMock()
        sock2.recv.return_value = b"EAP state=SUCCESS\nsuppPortStatus=Authorized\n"
        sup.ctrl.request = MagicMock(side_effect=[(sock1, ""), (sock2, "")])
        sup.lost = MagicMock()

        sup.check(100.0)
        sup.check(100.0 + daemon.PROBE_TIMEOUT)
        self.assertEqual(sup.probe_failures, 1)
        sup.lost.assert_not_called()

        sup.check(100.0 + daemon.PROBE_TIMEOUT + daemon.ATTACH_RETRY)
        sup.on_probe()
        self.assertEqual(sup.probe_failures, 0)
        self.assertTrue(sup.ctrl.attached)
        self.assertEqual(sup.state, "authenticated")
        sup.lost.assert_not_called()

    def test_probe_syncs_missed_authorization_loss(self):
        sup = make_sup()
        sup.on_event("<3>CTRL-EVENT-EAP-SUCCESS")
        sup.kicked_at = 1.0
        sock = MagicMock()
        sock.recv.return_value = b"EAP state=IDLE\nsuppPortStatus=Unauthorized\n"
        sup.probe_sock = sock
        sup.probe_local = ""

        with patch.object(daemon.time, "monotonic", return_value=500.0):
            sup.on_probe()
        self.assertFalse(sup.port_authorized)
        self.assertEqual(sup.state, "authenticating")
        self.assertEqual(sup.kicked_at, 500.0)

    def test_probe_fail_reply_counts_as_failure(self):
        sup = make_sup()
        sup.on_event("<3>CTRL-EVENT-EAP-SUCCESS")
        sup.lost = MagicMock()
        for expected in range(1, daemon.PROBE_FAILURES):
            sock = MagicMock()
            sock.recv.return_value = b"FAIL\n"
            sup.probe_sock = sock
            sup.probe_local = ""
            sup.on_probe()
            self.assertEqual(sup.probe_failures, expected)
            sup.lost.assert_not_called()
        sock = MagicMock()
        sock.recv.return_value = b"FAIL\n"
        sup.probe_sock = sock
        sup.probe_local = ""
        sup.on_probe()
        sup.lost.assert_called_once()


class LinkMonitorResilienceTest(unittest.TestCase):
    def setUp(self):
        logging = patch.object(daemon, "log")
        logging.start()
        self.addCleanup(logging.stop)

    def test_parse_ifconfig_extracts_status_and_usable_ips(self):
        sample = """vtnet1: flags=8843<UP,BROADCAST,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 169.254.1.2 netmask 0xffff0000
\tinet 172.31.0.10 netmask 0xffffff00 broadcast 172.31.0.255
\tinet6 fe80::1%vtnet1 prefixlen 64 scopeid 0x2
\tinet6 2001:db8::99 prefixlen 64 tentative
\tinet6 2001:db8::10 prefixlen 64 autoconf
\tstatus: active
"""
        self.assertEqual(daemon.parse_ifconfig(sample), (True, "172.31.0.10", "2001:db8::10"))
        self.assertEqual(daemon.parse_ifconfig("\tstatus: no carrier\n"), (False, None, None))
        self.assertEqual(daemon.parse_ifconfig("lo0: flags=8049<UP,LOOPBACK>\n"), (None, None, None))

    def test_periodic_link_check_reconciles_missed_down_and_up(self):
        sup = make_sup()
        sup.on_event("<3>CTRL-EVENT-EAP-SUCCESS")
        sup.reauthenticate = MagicMock(return_value="")
        sup.next_link_check = 100.0

        # Simulate link down missed by route -n monitor
        down_proc = MagicMock()
        down_proc.poll.return_value = 0
        down_proc.stdout = MagicMock()
        down_proc.stdout.fileno.return_value = 10
        down_proc.stdout.read.side_effect = [b"\tstatus: no carrier\n", b""]

        with patch.object(daemon.subprocess, "Popen", return_value=down_proc), \
             patch.object(daemon.os, "set_blocking"):
            self.assertFalse(sup.check_link(100.0))
            self.assertTrue(sup.check_link(100.1))

        self.assertFalse(sup.link)
        self.assertEqual(sup.state, "link down")
        self.assertFalse(sup.port_authorized)

        # Simulate link back up missed by route -n monitor
        up_proc = MagicMock()
        up_proc.poll.return_value = 0
        up_proc.stdout = MagicMock()
        up_proc.stdout.fileno.return_value = 11
        up_proc.stdout.read.side_effect = [b"\tinet 172.31.0.10 netmask 0xffffff00\n\tstatus: active\n", b""]

        with patch.object(daemon.subprocess, "Popen", return_value=up_proc), \
             patch.object(daemon.os, "set_blocking"):
            self.assertFalse(sup.check_link(100.1 + daemon.LINK_CHECK_INTERVAL))
            self.assertTrue(sup.check_link(100.2 + daemon.LINK_CHECK_INTERVAL))

        self.assertTrue(sup.link)
        self.assertEqual(sup.ipv4, "172.31.0.10")
        sup.reauthenticate.assert_called_once_with("link up")

    def test_periodic_link_check_kills_hung_ifconfig_without_blocking(self):
        sup = make_sup()
        sup.next_link_check = 50.0
        hung = MagicMock()
        hung.poll.return_value = None
        hung.stdout = MagicMock()
        hung.stdout.fileno.return_value = 12
        hung.stdout.read.return_value = None

        with patch.object(daemon.subprocess, "Popen", return_value=hung), \
             patch.object(daemon.os, "set_blocking"):
            sup.check_link(50.0)
            self.assertIs(sup.link_proc, hung)
            sup.check_link(50.0 + daemon.LINK_QUERY_TIMEOUT - 0.1)
            hung.kill.assert_not_called()
            sup.check_link(50.0 + daemon.LINK_QUERY_TIMEOUT)
            hung.kill.assert_called_once()
            self.assertIsNone(sup.link_proc)

    def test_monitor_eof_stops_monitor(self):
        d = daemon.Daemon({"supplicants": [{"interface": "wan", "device": "vtnet1", "config": "u"}]})
        mon = MagicMock()
        mon.poll.return_value = None
        mon.stdout = MagicMock()
        mon.stdout.read.return_value = b""
        d.monitor = mon
        d.on_monitor()
        mon.kill.assert_called_once()
        self.assertIsNone(d.monitor)

    def test_monitor_event_clears_suspicion(self):
        d = daemon.Daemon({"supplicants": [{"interface": "wan", "device": "vtnet1", "config": "u"}]})
        mon = MagicMock()
        mon.stdout = MagicMock()
        mon.stdout.read.return_value = b"repl iface iface#2 vtnet1 admin UP oper DOWN mtu 1500\n"
        d.monitor = mon
        d.monitor_buf = b""
        d.monitor_suspect_at = 100.0
        d.on_monitor()
        self.assertIsNone(d.monitor_suspect_at)
        self.assertFalse(d.supplicants["vtnet1"].link)


class FailedRetryTest(unittest.TestCase):
    def setUp(self):
        logging = patch.object(daemon, "log")
        logging.start()
        self.addCleanup(logging.stop)

    def test_timeout_failure_retries_with_capped_backoff(self):
        sup = make_sup()
        sup.next_probe = 10 ** 9
        sup.state = "authenticating"
        sup.sync_status = MagicMock()
        sup.reauthenticate = MagicMock(return_value="")

        with patch.object(daemon.time, "monotonic", return_value=100.0):
            sup.on_event("<3>CTRL-EVENT-EAP-TIMEOUT-FAILURE")
        self.assertEqual(sup.state, "failed")
        self.assertEqual(sup.failure_kind, "timeout")

        expected_delays = [20, 40, 80, 160, 300, 300]
        now = 100.0
        for idx, delay in enumerate(expected_delays, start=1):
            sup.check(now + delay - 1)
            self.assertEqual(sup.reauthenticate.call_count, idx - 1)
            now += delay
            sup.check(now)
            self.assertEqual(sup.reauthenticate.call_count, idx)
            # Keep state failed to verify the next backoff interval
            sup.state = "failed"
            sup.failure_kind = "timeout"

        sup.on_event("<3>CTRL-EVENT-EAP-SUCCESS")
        self.assertEqual(sup.failed_retries, 0)
        self.assertIsNone(sup.failure_kind)

    def test_timeout_failure2_and_following_eap_failure_keep_timeout_kind(self):
        sup = make_sup()
        sup.next_probe = 10 ** 9
        sup.sync_status = MagicMock()
        sup.reauthenticate = MagicMock(return_value="")

        with patch.object(daemon.time, "monotonic", return_value=200.0):
            sup.on_event("<3>CTRL-EVENT-EAP-TIMEOUT-FAILURE2")
            sup.on_event("<3>CTRL-EVENT-EAP-FAILURE")
        self.assertEqual(sup.failure_kind, "timeout")
        self.assertEqual(sup.last_error, "authentication timed out")

        sup.check(200.0 + daemon.FAILED_RETRY_BASE)
        sup.reauthenticate.assert_called_once_with("authentication timed out")

    def test_cert_credentials_and_rejected_failures_do_not_daemon_retry(self):
        for events, expected_kind in [
            (["<3>CTRL-EVENT-EAP-TLS-CERT-ERROR reason=1 err='bad ca'", "<3>CTRL-EVENT-EAP-FAILURE"], "cert"),
            (["<3>CTRL-REQ-PASSWORD-0:Password needed"], "credentials"),
            (["<3>CTRL-EVENT-EAP-FAILURE"], "rejected"),
        ]:
            sup = make_sup()
            sup.next_probe = 10 ** 9
            sup.reauthenticate = MagicMock(return_value="")
            for ev in events:
                sup.on_event(ev)
            self.assertEqual(sup.state, "failed")
            self.assertEqual(sup.failure_kind, expected_kind)
            for dt in (10, 30, 60, 300, 3600, 30 * 86400):
                sup.check(100.0 + dt)
            sup.reauthenticate.assert_not_called()

    def test_timeout_during_backed_off_authenticating_continues_retrying(self):
        sup = make_sup()
        sup.next_probe = 10 ** 9
        sup.state = "authenticating"
        sup.retries = 1  # EAP_RESULT_TIMEOUT * 2 = 40s > wpa_supplicant 30s authPeriod
        sup.kicked_at = 100.0
        sup.eap_started = True
        sup.sync_status = MagicMock()
        sup.reauthenticate = MagicMock(return_value="")

        with patch.object(daemon.time, "monotonic", return_value=130.0):
            sup.on_event("<3>CTRL-EVENT-EAP-TIMEOUT-FAILURE")
        self.assertEqual(sup.state, "failed")
        sup.check(130.0 + daemon.FAILED_RETRY_BASE)
        sup.reauthenticate.assert_called_once_with("authentication timed out")


class BoundedBlockingAndDaemonWatchdogTest(unittest.TestCase):
    def setUp(self):
        logging = patch.object(daemon, "log")
        logging.start()
        self.addCleanup(logging.stop)

    def test_link_state_times_out_and_kills_hung_ifconfig(self):
        sup = make_sup()
        real_popen = subprocess.Popen

        def slow_ifconfig(_args, **kwargs):
            return real_popen([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)

        with patch.object(daemon, "LINK_QUERY_TIMEOUT", 0.2), \
             patch.object(daemon.subprocess, "Popen", side_effect=slow_ifconfig):
            self.assertIsNone(sup.link_state())

    def test_daemon_ping_control_command(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = os.path.join(tmpdir, "wan8021xd")
            with patch.object(daemon, "DAEMON_SOCK", sock_path):
                d = daemon.Daemon({"supplicants": []})
                d.start_control()
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                cli_path = os.path.join(tmpdir, "cli")
                cli.bind(cli_path)
                cli.connect(sock_path)
                cli.settimeout(2)
                cli.send(b"PING")
                d.on_control()
                self.assertEqual(cli.recv(1024), b"PONG")
                cli.close()
                d.control.close()

    def test_daemon_loop_watchdog_aborts_and_kills_managed_children_only(self):
        d = daemon.Daemon({"supplicants": [{"interface": "wan", "device": "vtnet1", "config": "u"}]})
        sup = d.supplicants["vtnet1"]
        sup.proc = MagicMock(pid=101)
        sup.proc.poll.return_value = None
        sup.link_proc = MagicMock(pid=102)
        sup.link_proc.poll.return_value = None
        sup.watchdog_proc = MagicMock(pid=103)
        sup.watchdog_proc.poll.return_value = None
        sup.dhcp_proc = MagicMock(pid=104)
        sup.dhcp_proc.poll.return_value = None
        d.monitor = MagicMock(pid=100)
        d.monitor.poll.return_value = None

        d.heartbeat = 100.0
        self.assertFalse(d.watchdog_check(100.0 + daemon.LOOP_WATCHDOG_TIMEOUT - 1))
        self.assertTrue(d.watchdog_check(100.0 + daemon.LOOP_WATCHDOG_TIMEOUT))

        killed = []
        with patch.object(daemon.os, "kill", side_effect=lambda pid, sig: killed.append((pid, sig))), \
             patch.object(daemon.os, "unlink"), \
             patch.object(daemon.os, "_exit") as exit_mock:
            d._watchdog_abort()

        self.assertEqual(sorted(p for p, _ in killed), [100, 101, 102, 103])
        self.assertNotIn(104, [p for p, _ in killed])
        exit_mock.assert_called_once_with(1)


class ConnectivityWatchdogTest(unittest.TestCase):
    def setUp(self):
        logging = patch.object(daemon, "log")
        logging.start()
        self.addCleanup(logging.stop)

    def test_watchdog_disabled_without_target(self):
        sup = make_sup({"watchdog_target": "", "watchdog_timeout": 3600})
        self.assertEqual(sup.watchdog_timeout, 0)
        sup.reauthenticate = MagicMock(return_value="")
        with patch.object(daemon.subprocess, "Popen") as popen:
            sup.check_watchdog(10000.0)
        popen.assert_not_called()
        sup.reauthenticate.assert_not_called()

    def test_watchdog_fed_by_successful_ping_never_reauthenticates(self):
        sup = make_sup({"watchdog_target": "1.1.1.1", "watchdog_timeout": 3600, "has_ipv4": True})
        self.assertEqual(sup.watchdog_interval, 60)
        sup.ipv4 = "172.31.0.10"
        sup.reauthenticate = MagicMock(return_value="")
        with patch.object(daemon.time, "monotonic", return_value=100.0):
            sup.on_event("<3>CTRL-EVENT-EAP-SUCCESS")

        proc = MagicMock()
        proc.poll.return_value = 0
        with patch.object(daemon.subprocess, "Popen", return_value=proc) as popen:
            for step in range(1, 600):  # 10 hours
                t = 100.0 + step * 60
                sup.check_watchdog(t)
                sup.check_watchdog(t + 1)

        self.assertGreater(popen.call_count, 500)
        sup.reauthenticate.assert_not_called()

    def test_watchdog_reauthenticates_after_timeout_without_feeding(self):
        sup = make_sup({"watchdog_target": "1.1.1.1", "watchdog_timeout": 3600, "has_ipv4": True})
        sup.ipv4 = "172.31.0.10"
        sup.reauthenticate = MagicMock(return_value="")
        with patch.object(daemon.time, "monotonic", return_value=1000.0):
            sup.on_event("<3>CTRL-EVENT-EAP-SUCCESS")

        failing = MagicMock()
        failing.poll.return_value = 1
        with patch.object(daemon.subprocess, "Popen", return_value=failing):
            for step in range(59):  # 59 minutes of failing pings
                t = 1000.0 + step * 60
                sup.check_watchdog(t)
                sup.check_watchdog(t + 1)
            sup.reauthenticate.assert_not_called()

            # At +3600s without feeding -> triggers reauthentication and resets timer
            sup.check_watchdog(1000.0 + 3600.0)
            sup.reauthenticate.assert_called_once_with("watchdog timeout")
            self.assertFalse(sup.port_authorized)

            # Does not immediately loop on the next tick
            sup.state = "authenticated"
            sup.check_watchdog(1000.0 + 3601.0)
            sup.reauthenticate.assert_called_once()

    def test_watchdog_command_binding_for_ipv4_ipv6_and_unnumbered(self):
        sup4 = make_sup({"watchdog_target": "1.1.1.1", "watchdog_timeout": 60, "has_ipv4": True})
        self.assertIsNone(sup4.watchdog_command())  # expects IPv4, none assigned yet
        sup4.ipv4 = "172.31.0.10"
        self.assertEqual(sup4.watchdog_command(),
                         [daemon.PING, "-4", "-n", "-c", "1", "-t", "2", "-S", "172.31.0.10", "1.1.1.1"])

        sup_unnumbered = make_sup({"watchdog_target": "1.1.1.1", "watchdog_timeout": 60, "has_ipv4": False})
        self.assertEqual(sup_unnumbered.watchdog_command(),
                         [daemon.PING, "-4", "-n", "-c", "1", "-t", "2", "1.1.1.1"])

        sup6_ll = make_sup({"watchdog_target": "fe80::1", "watchdog_timeout": 60, "has_ipv6": True})
        self.assertEqual(sup6_ll.watchdog_command(),
                         [daemon.PING, "-6", "-n", "-c", "1", "-t", "2", "-I", "vtnet1", "fe80::1"])

        sup6 = make_sup({"watchdog_target": "2606:4700:4700::1111", "watchdog_timeout": 60, "has_ipv6": True})
        self.assertIsNone(sup6.watchdog_command())
        sup6.ipv6 = "2001:db8::10"
        self.assertEqual(sup6.watchdog_command(),
                         [daemon.PING, "-6", "-n", "-c", "1", "-t", "2", "-S", "2001:db8::10", "2606:4700:4700::1111"])

    def test_watchdog_paused_on_link_down_cert_and_credential_errors(self):
        sup = make_sup({"watchdog_target": "1.1.1.1", "watchdog_timeout": 30, "has_ipv4": False})
        sup.reauthenticate = MagicMock(return_value="")

        sup.on_link(False)
        sup.check_watchdog(100.0)
        sup.check_watchdog(500.0)
        sup.reauthenticate.assert_not_called()

        sup.link = True
        sup.on_event("<3>CTRL-EVENT-EAP-TLS-CERT-ERROR reason=1 err='bad ca'")
        sup.check_watchdog(600.0)
        sup.check_watchdog(1000.0)
        sup.reauthenticate.assert_not_called()

        sup.on_event("<3>CTRL-REQ-PASSWORD-0:Password needed")
        sup.check_watchdog(1100.0)
        sup.check_watchdog(1500.0)
        sup.reauthenticate.assert_not_called()

    def test_watchdog_kills_hung_ping_without_feeding(self):
        sup = make_sup({"watchdog_target": "1.1.1.1", "watchdog_timeout": 30, "has_ipv4": False})
        sup.reauthenticate = MagicMock(return_value="")
        with patch.object(daemon.time, "monotonic", return_value=100.0):
            sup.on_event("<3>CTRL-EVENT-EAP-SUCCESS")

        hung = MagicMock()
        hung.poll.return_value = None
        with patch.object(daemon.subprocess, "Popen", return_value=hung):
            sup.check_watchdog(100.0)
            self.assertIs(sup.watchdog_proc, hung)
            sup.check_watchdog(100.0 + daemon.WATCHDOG_PING_TIMEOUT)
            hung.terminate.assert_called_once()
            self.assertIsNone(sup.watchdog_proc)
            self.assertEqual(sup.watchdog_fed_at, 100.0)  # not fed!


if __name__ == "__main__":
    unittest.main()
