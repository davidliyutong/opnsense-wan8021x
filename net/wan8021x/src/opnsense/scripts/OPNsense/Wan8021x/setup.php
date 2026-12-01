#!/usr/local/bin/php
<?php

/*
 * Copyright (C) 2026 yutong.li
 * All rights reserved.
 *
 * Redistribution and use in source and binary forms, with or without
 * modification, are permitted provided that the following conditions are met:
 *
 * 1. Redistributions of source code must retain the above copyright notice,
 *    this list of conditions and the following disclaimer.
 *
 * 2. Redistributions in binary form must reproduce the above copyright
 *    notice, this list of conditions and the following disclaimer in the
 *    documentation and/or other materials provided with the distribution.
 *
 * THIS SOFTWARE IS PROVIDED ``AS IS'' AND ANY EXPRESS OR IMPLIED WARRANTIES,
 * INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY
 * AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE
 * AUTHOR BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY,
 * OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
 * SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
 * INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
 * CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
 * ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
 * POSSIBILITY OF SUCH DAMAGE.
 */

/*
 * Render one wpa_supplicant configuration per enabled supplicant into
 * /var/etc/wan8021x and the index (supplicants.json) the daemon starts from.
 *
 * Everything is written to a staging directory first and swapped in only
 * when complete, so a failure (e.g. a full disk) leaves the previous set
 * intact and exits non-zero. rc.d/wan8021x serializes runs.
 */

require_once 'config.inc';
require_once 'util.inc';

use OPNsense\Wan8021x\Wan8021x;

const CONF_DIR = '/var/etc/wan8021x';
const CTRL_DIR = '/var/run/wan8021x';

/**
 * wpa_supplicant parses an unquoted string value as hex, which sidesteps any
 * quoting or escaping issue with user supplied identities and passwords.
 */
function wpa_string(string $value): string
{
    return bin2hex($value);
}

function fail(string $message)
{
    global $stage;
    syslog(LOG_ERR, "wan8021x: {$message}, keeping the previous configuration");
    fwrite(STDERR, "wan8021x: {$message}\n");
    if (!empty($stage) && is_dir($stage)) {
        array_map('unlink', glob("{$stage}/*"));
        rmdir($stage);
    }
    exit(1);
}

/**
 * @param string $name file name inside the configuration directory
 */
function write_file(string $name, string $content)
{
    global $stage;
    $path = "{$stage}/{$name}";
    if (file_put_contents($path, $content) !== strlen($content) || !chmod($path, 0600)) {
        fail("cannot write {$name}");
    }
}

function ca_pem(string $refid): ?string
{
    foreach (config_read_array('ca', false) as $ca) {
        if ($ca['refid'] == $refid && !empty($ca['crt'])) {
            return base64_decode($ca['crt']);
        }
    }
    return null;
}

/* files carry their final paths (wpa_supplicant reads the CA from there), they are written below $stage */
$stage = CONF_DIR . '.new';
$previous = CONF_DIR . '.old';
foreach ([$stage, $previous] as $dir) {
    if (is_dir($dir)) {
        array_map('unlink', glob("{$dir}/*"));
        rmdir($dir);
    }
}
if (!mkdir($stage, 0700)) {
    $stage = null;
    fail('cannot create ' . CONF_DIR . '.new');
}

$mdl = new Wan8021x();
$index = [];
/* interfaces without a device yet, the plugin hook starts them once they have one */
$unresolved = [];

if ($mdl->general->enabled->isEqual('1')) {
    foreach ($mdl->supplicants->supplicant->iterateItems() as $uuid => $sup) {
        if (!$sup->enabled->isEqual('1')) {
            continue;
        }
        $ifname = $sup->interface->getValue();
        $device = $mdl->deviceOf($ifname);
        if ($device == '') {
            syslog(LOG_ERR, "wan8021x: interface {$ifname} has no usable device, skipped");
            $unresolved[] = $ifname;
            continue;
        }

        $network = [
            'key_mgmt=IEEE8021X',
            'eapol_flags=0',
            'eap=' . $sup->eap_method->getValue(),
            'identity=' . wpa_string($sup->identity->getValue()),
            'password=' . wpa_string($sup->password->getValue()),
            'phase2="auth=' . $sup->phase2->getValue() . '"',
        ];
        if (!$sup->anonymous_identity->isEmpty()) {
            $network[] = 'anonymous_identity=' . wpa_string($sup->anonymous_identity->getValue());
        }
        if (!$sup->ca->isEmpty()) {
            $pem = ca_pem($sup->ca->getValue());
            if ($pem === null) {
                syslog(LOG_ERR, "wan8021x: certificate authority for {$ifname} not found, skipped");
                continue;
            }
            write_file("{$device}-ca.pem", $pem);
            $network[] = 'ca_cert="' . CONF_DIR . "/{$device}-ca.pem" . '"';
            if (!$sup->domain_match->isEmpty()) {
                $network[] = 'domain_suffix_match=' . wpa_string($sup->domain_match->getValue());
            }
        }

        $lines = array_merge(
            [
                '# generated by os-wan8021x, do not edit',
                'ctrl_interface=' . CTRL_DIR,
                'ap_scan=0',
                'eapol_version=' . $sup->eapol_version->getValue(),
                'network={',
            ],
            array_map(function ($line) {
                return "\t" . $line;
            }, $network),
            ['}', '']
        );
        write_file("{$device}.conf", implode("\n", $lines));

        $ifcfg = config_read_array('interfaces', $ifname, false);
        $index[] = [
            'uuid' => $uuid,
            'interface' => $ifname,
            'description' => $sup->description->getValue(),
            'device' => $device,
            'config' => CONF_DIR . "/{$device}.conf",
            'watchdog_target' => $sup->watchdog_target->getValue(),
            'watchdog_timeout' => (int)$sup->watchdog_timeout->getValue(),
            'has_ipv4' => !empty($ifcfg['ipaddr']) && $ifcfg['ipaddr'] !== 'none',
            'has_ipv6' => !empty($ifcfg['ipaddrv6']) && $ifcfg['ipaddrv6'] !== 'none',
        ];
    }
}

write_file('supplicants.json', json_encode([
    'debug' => $mdl->general->debug->isEqual('1'),
    'supplicants' => $index,
    'unresolved' => $unresolved,
], JSON_PRETTY_PRINT) . "\n");

/* the daemon is stopped while this runs, nothing reads the directory during the swap */
if (is_dir(CONF_DIR) && !rename(CONF_DIR, $previous)) {
    fail('cannot replace ' . CONF_DIR);
}
if (!rename($stage, CONF_DIR)) {
    rename($previous, CONF_DIR);
    fail('cannot replace ' . CONF_DIR);
}
$stage = null;
if (is_dir($previous)) {
    array_map('unlink', glob("{$previous}/*"));
    rmdir($previous);
}
