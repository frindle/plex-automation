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


def webhook_env(text):
    """{key: value} of arr-webhook's environment block, read as text (no yaml dependency)."""
    body = text.split('\n  arr-webhook:', 1)[1]
    return dict(re.findall(r'^      ([A-Z_]+): (.*)$', body, re.M))


def test_usenet_file_alone_still_gives_arr_webhook_its_sabnzbd_env():
    """An existing install lists only docker-compose.usenet.yml in COMPOSE_FILE: its watch hold must survive
    the next update.sh (without SABNZBD_URL the Usenet reconcile drops every held job)."""
    t = read('docker-compose.usenet.yml')
    assert services(t) == ['sabnzbd', 'arr-webhook']
    env = webhook_env(t)
    for k in ('SABNZBD_URL', 'SABNZBD_API_KEY', 'SABNZBD_COMPLETE_DIR', 'SABNZBD_CATEGORY_RADARR', 'SABNZBD_CATEGORY_SONARR'):
        assert k in env, k


def test_both_files_set_identical_values_so_loading_both_merges_harmlessly():
    assert webhook_env(read('docker-compose.usenet.yml')) == webhook_env(read('docker-compose.usenet-webhook.yml'))


def test_enable_lines_name_the_right_files():
    env_example = read('.env.example')
    assert 'docker-compose.yml[:docker-compose.tiering.yml]:docker-compose.usenet-webhook.yml' in env_example
    assert 'COMPOSE_FILE needs only' not in env_example
    wh = read('docker-compose.usenet-webhook.yml')
    assert 'docker-compose.yml:docker-compose.tiering.yml:docker-compose.usenet-webhook.yml' in wh
    assert 'watch-hold' in wh and 'USENET_ACCOUNT_CONNECTIONS' in wh and 'ALTMOUNT_CONNECTIONS' in wh
    assert 'watch-hold' in env_example


def test_env_example_tells_a_moved_sabnzbd_url_to_use_moved_from_with_a_dry_run_first():
    """A plain --apply after an IP-to-name change adds a second client next to the old one (grabs get split)."""
    t = read('.env.example')
    assert 'rerun scripts/setup-usenet-arrs.py --apply: it updates' not in t
    assert 'python3 scripts/setup-usenet-arrs.py --moved-from OLD_HOST:PORT --sab-url' in t
    dry = t.index('--moved-from OLD_HOST:PORT --sab-url')
    assert 'dry run' in t[dry - 300:dry] and '--apply' in t[dry:dry + 300]
