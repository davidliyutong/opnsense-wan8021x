"""Model validation, secret handling and the GUI page."""
import vmlib
from conftest import authorized, vm_sh, wait_for


def test_pap_requires_ttls(plugin):
    r = plugin.add(eap_method="PEAP", phase2="PAP")
    assert r["result"] == "failed"
    assert "supplicant.phase2" in r["validations"]


def test_domain_requires_ca(plugin):
    r = plugin.add(domain_match="example.test")
    assert r["result"] == "failed"
    assert "supplicant.domain_match" in r["validations"]


def test_one_supplicant_per_interface(plugin):
    assert plugin.add()["result"] == "saved"
    r = plugin.add()
    assert r["result"] == "failed"
    assert "supplicant.interface" in r["validations"]


def test_domain_wildcard_rejected(plugin, ca_refs):
    r = plugin.add(ca=ca_refs["ca"], domain_match="*.example.test")
    assert r["result"] == "failed"
    assert "supplicant.domain_match" in r["validations"]


def test_line_breaks_rejected(plugin):
    r = plugin.add(identity="alice\nnetwork={")
    assert r["result"] == "failed"
    assert "supplicant.identity" in r["validations"]


def test_control_characters_rejected(plugin):
    """config.xml cannot hold them, saving would silently change the credential."""
    r = plugin.add(identity="abc\u0000def", password="pass\u0001word")
    assert r["result"] == "failed"
    assert {"supplicant.identity", "supplicant.password"} <= set(r["validations"])


def test_password_is_write_only(plugin):
    uuid = plugin.configure()
    assert vmlib.api("GET", f"wan8021x/settings/get_supplicant/{uuid}")["supplicant"]["password"] == ""
    # saving without a password keeps the stored one
    r = vmlib.api("POST", f"wan8021x/settings/set_supplicant/{uuid}", {"supplicant": {"identity": "alice"}})
    assert r["result"] == "saved", r
    plugin.apply()
    assert "password=" + b"alice-secret".hex() in vm_sh("cat /var/etc/wan8021x/vtnet1.conf")


def test_secrets_not_exposed(plugin):
    plugin.configure()
    listing = vm_sh("ls -ld /var/etc/wan8021x /var/etc/wan8021x/vtnet1.conf")
    assert listing.startswith("drwx------")
    assert "\n-rw-------" in "\n" + listing.split("\n", 1)[1]
    logs = vm_sh("cat /var/log/wan8021x/*.log /var/log/system/*.log 2>/dev/null")
    assert "alice-secret" not in logs
    assert b"alice-secret".hex() not in logs


def test_gui_page(gui_session):
    """The settings page renders (volt + forms compile) for a logged in user."""
    session, base = gui_session
    page = session.get(f"{base}/ui/wan8021x", timeout=60)
    assert page.status_code == 200
    assert "supplicantStatus" in page.text
    assert "/api/wan8021x/settings/search_supplicant" in page.text


def test_log_lines_not_double_prefixed(plugin):
    plugin.configure()
    wait_for(lambda: authorized(), timeout=30, what="authentication")
    logs = vm_sh("cat /var/log/wan8021x/*.log")
    assert "CTRL-EVENT-EAP-SUCCESS" in logs
    assert "vtnet1: vtnet1:" not in logs.split("starting supplicant")[-1]


def test_password_not_in_search_or_model(plugin):
    plugin.configure()
    rows = vmlib.api("GET", "wan8021x/settings/search_supplicant")["rows"]
    assert rows and all("password" not in row and "%password" not in row for row in rows)
    assert "alice-secret" not in str(vmlib.api("GET", "wan8021x/settings/get"))
    # the password must not be usable as a search oracle either
    found = vmlib.api("GET", "wan8021x/settings/search_supplicant?searchPhrase=alice-secret")["rows"]
    assert found == []


def test_watchdog_validation(plugin):
    """Watchdog target accepts a single IPv4/IPv6 (or empty); timeout stays within bounds."""
    for bad in ("not-an-ip", "1.1.1.1/24", "any"):
        r = plugin.add(watchdog_target=bad)
        assert r["result"] == "failed", bad
        assert "supplicant.watchdog_target" in r["validations"], r
    for bad in ("5", "90000"):
        r = plugin.add(watchdog_target="1.1.1.1", watchdog_timeout=bad)
        assert r["result"] == "failed", bad
        assert "supplicant.watchdog_timeout" in r["validations"], r
    plugin.configure(watchdog_target="172.31.0.1", watchdog_timeout="3600")
    cfg = vm_sh("cat /var/etc/wan8021x/supplicants.json")
    assert '"watchdog_target": "172.31.0.1"' in cfg and '"watchdog_timeout": 3600' in cfg, cfg


def test_hooks_are_callable():
    """Every function the plugin registers with core runs without a fatal error (core swallows
    them at runtime, e.g. a helper that no longer exists in this OPNsense release)."""
    out = vm_sh("""php -r 'require_once "config.inc"; require_once "util.inc";
        require_once "plugins.inc.d/wan8021x.inc";
        wan8021x_services(); wan8021x_syslog(); wan8021x_enabled();
        foreach (wan8021x_configure() as $tasks) { foreach ($tasks as $task) { explode(":", $task)[0](false); } }
        echo "hooks ok";' 2>&1""")
    assert "hooks ok" in out and "Fatal" not in out, out
