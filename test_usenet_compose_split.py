"""The arr-webhook SABnzbd env lives in its own compose file, so a hand-installed SABnzbd needs no sabnzbd service."""
import re


def read(name):
    with open(name, encoding='utf-8') as f:
        return f.read()


def services(text):
    return re.findall(r'^  ([a-z][a-z0-9-]*):\s*$', text.split('\nservices:', 1)[1], re.M)


def test_webhook_file_has_env_only():
    t = read('docker-compose.usenet-webhook.yml')
    assert services(t) == ['arr-webhook']
    for k in ('SABNZBD_URL', 'SABNZBD_API_KEY', 'SABNZBD_COMPLETE_DIR', 'SABNZBD_CATEGORY_RADARR', 'SABNZBD_CATEGORY_SONARR'):
        assert f'      {k}:' in t
    assert not re.search(r'^    (image|build|volumes|networks|container_name):', t, re.M)


def test_sabnzbd_service_file_no_longer_overrides_webhook():
    t = read('docker-compose.usenet.yml')
    assert services(t) == ['sabnzbd']
    assert 'arr-webhook:' not in t.split('\nservices:', 1)[1]
