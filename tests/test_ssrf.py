import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as appmod  # noqa: E402


class IpBlockedTests(unittest.TestCase):
    def test_blocked_ips(self):
        for ip in ('127.0.0.1', '169.254.169.254', '::1', '::ffff:127.0.0.1', '0.0.0.0',
                   '10.1.2.3', '172.16.0.1', '192.168.1.1', '100.64.0.1', '100.127.255.254',
                   'fe80::1', 'fc00::1', '224.0.0.1', '::ffff:10.0.0.1', '64:ff9b::7f00:1'):
            with self.subTest(ip=ip):
                self.assertTrue(appmod._ip_blocked(ip))

    def test_allowed_ips(self):
        for ip in ('8.8.8.8', '1.1.1.1', '2606:4700:4700::1111'):
            with self.subTest(ip=ip):
                self.assertFalse(appmod._ip_blocked(ip))


class IsSafeUrlTests(unittest.TestCase):
    def test_blocked_urls(self):
        for url in ('http://127.0.0.1/', 'http://169.254.169.254/latest/meta-data/', 'http://[::1]/',
                    'http://[::ffff:127.0.0.1]/', 'http://0.0.0.0/', 'http://10.0.0.5/',
                    'http://100.64.1.1/', 'http://localhost/', 'http://localhost:8080/x',
                    'http://user:pass@127.0.0.1/', 'http://example.com@127.0.0.1/',
                    'http://2130706433/', 'file:///etc/passwd', 'ftp://example.com/', '', None):
            with self.subTest(url=url):
                self.assertFalse(appmod.is_safe_url(url))

    def test_public_ip_literal_allowed(self):
        self.assertTrue(appmod.is_safe_url('https://8.8.8.8/'))
        self.assertTrue(appmod.is_safe_url('http://user:pass@8.8.8.8/'))

    def test_sxyprn_host(self):
        self.assertTrue(appmod.is_sxyprn_host('https://sxyprn.com/post/1'))
        self.assertTrue(appmod.is_sxyprn_host('https://www.sxyprn.com/post/1'))
        self.assertFalse(appmod.is_sxyprn_host('https://evil.com/?u=sxyprn.com'))
        self.assertFalse(appmod.is_sxyprn_host('https://notsxyprn.com/'))


def _make_server(handler_factory):
    srv = HTTPServer(('127.0.0.1', 0), handler_factory)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


class SafeGetTests(unittest.TestCase):
    def setUp(self):
        self.hits = []
        hits = self.hits

        class Secret(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'SECRET')

            def log_message(self, *a):
                pass

        self.secret = _make_server(Secret)
        self.secret_url = f'http://127.0.0.1:{self.secret.server_port}/secret'
        secret_url = self.secret_url

        class Redirector(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/ok':
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'OK')
                    return
                if self.path == '/loop':
                    self.send_response(302)
                    self.send_header('Location', '/loop')
                else:
                    self.send_response(302)
                    self.send_header('Location', secret_url)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.redir = _make_server(Redirector)
        self.redir_port = self.redir.server_port
        self.redir_url = f'http://127.0.0.1:{self.redir_port}/'

    def tearDown(self):
        for s in (self.secret, self.redir):
            s.shutdown()
            s.server_close()

    def _allow_only_first(self):
        # Yalnızca ilk hop (redirector) için loopback engelini kaldırır; ikinci hop gerçek mantıkla engellenir.
        real = appmod.is_safe_url
        port = str(self.redir_port)
        return mock.patch.object(appmod, 'is_safe_url', lambda u: f':{port}/' in u or real(u))

    def test_redirect_to_loopback_blocked(self):
        with self._allow_only_first(), mock.patch.object(appmod, '_verify_connected_peer', lambda sock: None):
            with self.assertRaises(appmod.UnsafeURLError):
                appmod.safe_get(self.redir_url, timeout=5)
        self.assertEqual(self.hits, [])  # gizli sunucuya hiç istek gitmemeli

    def test_redirect_followed_when_everything_allowed(self):
        with mock.patch.object(appmod, 'is_safe_url', lambda u: True), \
             mock.patch.object(appmod, '_ip_blocked', lambda ip: False):
            r = appmod.safe_get(self.redir_url, timeout=5)
        self.assertEqual(r.content, b'SECRET')
        self.assertEqual(self.hits, ['/secret'])

    def test_peer_ip_check_blocks_connection(self):
        # URL kontrolü atlatılmış (DNS rebinding benzeri) olsa bile bağlantı sonrası peer IP kontrolü engeller.
        with mock.patch.object(appmod, 'is_safe_url', lambda u: True):
            with self.assertRaises(appmod.UnsafeURLError):
                appmod.safe_get(self.redir_url + 'ok', timeout=5)

    def test_too_many_redirects(self):
        with mock.patch.object(appmod, 'is_safe_url', lambda u: True), \
             mock.patch.object(appmod, '_ip_blocked', lambda ip: False):
            with self.assertRaises(appmod.requests.exceptions.TooManyRedirects):
                appmod.safe_get(self.redir_url + 'loop', max_redirects=3, timeout=5)

    def test_validate_input_url_blocks_redirect_chain(self):
        with self._allow_only_first(), mock.patch.object(appmod, '_verify_connected_peer', lambda sock: None):
            ok, err = appmod.validate_input_url(self.redir_url)
        self.assertFalse(ok)
        self.assertEqual(self.hits, [])

    def test_validate_input_url_rejects_loopback_directly(self):
        self.assertFalse(appmod.validate_input_url('http://127.0.0.1/')[0])


class CffiGetTests(unittest.TestCase):
    def test_cffi_redirect_to_private_blocked(self):
        class Resp:
            def __init__(self, code, loc=None):
                self.status_code = code
                self.headers = {'Location': loc} if loc else {}

        class Sess:
            def __init__(self):
                self.calls = []

            def get(self, url, **kw):
                assert kw.get('allow_redirects') is False
                self.calls.append(url)
                return Resp(302, 'http://169.254.169.254/latest/meta-data/')

        s = Sess()
        with mock.patch.object(appmod, 'is_safe_url', lambda u: u.startswith('https://example.test')):
            with self.assertRaises(appmod.UnsafeURLError):
                appmod.safe_cffi_get(s, 'https://example.test/', timeout=5)
        self.assertEqual(s.calls, ['https://example.test/'])


class PostRedirectTests(unittest.TestCase):
    def test_safe_request_post_redirect_to_loopback_blocked(self):
        hits = []

        class Secret(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            do_POST = do_GET

            def log_message(self, *a):
                pass

        secret = _make_server(Secret)
        secret_url = f'http://127.0.0.1:{secret.server_port}/secret'

        class Redir(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(307)
                self.send_header('Location', secret_url)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def log_message(self, *a):
                pass

        redir = _make_server(Redir)
        redir_port = str(redir.server_port)
        real = appmod.is_safe_url
        try:
            with mock.patch.object(appmod, 'is_safe_url', lambda u: f':{redir_port}/' in u or real(u)),                  mock.patch.object(appmod, '_verify_connected_peer', lambda sock: None):
                with self.assertRaises(appmod.UnsafeURLError):
                    appmod.safe_request('POST', f'http://127.0.0.1:{redir_port}/', data={'a': '1'}, timeout=5)
        finally:
            for srv in (secret, redir):
                srv.shutdown()
                srv.server_close()
        self.assertEqual(hits, [])

    def test_safe_request_unsafe_post_target_not_sent(self):
        with self.assertRaises(appmod.UnsafeURLError):
            appmod.safe_request('POST', 'http://169.254.169.254/latest/', data={'a': '1'}, timeout=2)

    def test_safe_request_does_not_remount_adapter(self):
        sess = appmod.requests.Session()
        with mock.patch.object(appmod, 'is_safe_url', lambda u: False):
            for _ in range(2):
                with self.assertRaises(appmod.UnsafeURLError):
                    appmod.safe_request('GET', 'http://example.test/', session=sess)
            first = sess.adapters['http://']
            with self.assertRaises(appmod.UnsafeURLError):
                appmod.safe_request('GET', 'http://example.test/', session=sess)
        self.assertIs(sess.adapters['http://'], first)
        self.assertIsInstance(first, appmod._SafeAdapter)

    def test_cffi_post_redirect_to_private_blocked(self):
        class Resp:
            def __init__(self, code, loc=None):
                self.status_code = code
                self.headers = {'Location': loc} if loc else {}

        class Sess:
            def __init__(self):
                self.calls = []

            def post(self, url, **kw):
                assert kw.get('allow_redirects') is False
                self.calls.append(('POST', url))
                return Resp(307, 'http://169.254.169.254/latest/meta-data/')

            def get(self, url, **kw):
                self.calls.append(('GET', url))
                return Resp(200)

        s = Sess()
        with mock.patch.object(appmod, 'is_safe_url', lambda u: u.startswith('https://example.test')):
            with self.assertRaises(appmod.UnsafeURLError):
                appmod.safe_cffi_post(s, 'https://example.test/api', data={'a': '1'}, timeout=5)
        self.assertEqual(s.calls, [('POST', 'https://example.test/api')])

    def test_cffi_post_unsafe_start_not_sent(self):
        class Sess:
            def post(self, *a, **kw):
                raise AssertionError('POST gönderilmemeliydi')

        with self.assertRaises(appmod.UnsafeURLError):
            appmod.safe_cffi_post(Sess(), 'http://127.0.0.1/api', data={'a': '1'})


class SizeLimitTests(unittest.TestCase):
    def _serve(self, size, with_length):
        class Big(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp4')
                if with_length:
                    self.send_header('Content-Length', str(size))
                self.end_headers()
                try:
                    sent = 0
                    while sent < size:
                        n = min(16384, size - sent)
                        self.wfile.write(b'x' * n)
                        sent += n
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        return _make_server(Big)

    def _run(self, with_length):
        srv = self._serve(200 * 1024, with_length)
        did = f'sizetest-{with_length}-{os.getpid()}'
        tmp = appmod.tempfile.gettempdir()
        try:
            with mock.patch.object(appmod, 'is_safe_url', lambda u: True),                  mock.patch.object(appmod, '_ip_blocked', lambda ip: False),                  mock.patch.object(appmod, 'MAX_DOWNLOAD_BYTES', 50 * 1024):
                appmod.download_direct_stream(did, f'http://127.0.0.1:{srv.server_port}/v.mp4', 'v.mp4', 'v')
        finally:
            srv.shutdown()
            srv.server_close()
        st = appmod.download_status[did]
        self.assertEqual(st['status'], 'error')
        self.assertIn('Boyut sınırı', st['error'])
        self.assertFalse(os.path.exists(os.path.join(tmp, f'{did}.part')))
        self.assertFalse(os.path.exists(os.path.join(tmp, f'{did}.mp4')))

    def test_direct_stream_content_length_over_limit(self):
        self._run(True)

    def test_direct_stream_chunked_over_limit(self):
        self._run(False)

    def test_error_message_is_generic(self):
        did = f'sizetest-err-{os.getpid()}'
        with mock.patch.object(appmod, 'safe_get', side_effect=RuntimeError('secret internal detail')):
            appmod.download_direct_stream(did, 'https://example.test/v.mp4', 'v.mp4', 'v')
        self.assertNotIn('secret internal detail', appmod.download_status[did]['error'])


class DownloadSlotTests(unittest.TestCase):
    def test_semaphore_limit(self):
        sem = appmod.download_slots
        got = [sem.acquire(blocking=False) for _ in range(appmod.MAX_CONCURRENT_DOWNLOADS)]
        try:
            self.assertTrue(all(got))
            self.assertFalse(sem.acquire(blocking=False))
        finally:
            for g in got:
                if g:
                    sem.release()

    def test_build_ydl_opts(self):
        o = appmod.build_ydl_opts({'x': 1}, download=True)
        self.assertTrue(o['ignoreconfig'])
        self.assertEqual(o['max_filesize'], appmod.MAX_DOWNLOAD_BYTES)
        self.assertNotIn('max_filesize', appmod.build_ydl_opts())
        with mock.patch.object(appmod, 'MAX_DOWNLOAD_BYTES', None):
            self.assertNotIn('max_filesize', appmod.build_ydl_opts(download=True))


class DownloadLimitConfigTests(unittest.TestCase):
    def _mb(self, value):
        env = {} if value is None else {'MAX_DOWNLOAD_MB': value}
        with mock.patch.dict(os.environ, env, clear=False):
            if value is None:
                os.environ.pop('MAX_DOWNLOAD_MB', None)
            return appmod._read_max_download_mb()

    def test_env_parsing(self):
        self.assertEqual(self._mb(None), 4096)
        self.assertEqual(self._mb(''), 4096)
        self.assertEqual(self._mb('1500'), 1500)
        self.assertEqual(self._mb(' 0 '), 0)
        self.assertEqual(self._mb('-5'), 4096)
        self.assertEqual(self._mb('abc'), 4096)

    def test_exceeds_limit(self):
        with mock.patch.object(appmod, 'MAX_DOWNLOAD_BYTES', 100):
            self.assertFalse(appmod._exceeds_download_limit(100))
            self.assertTrue(appmod._exceeds_download_limit(101))
            self.assertFalse(appmod._exceeds_download_limit(None))
        with mock.patch.object(appmod, 'MAX_DOWNLOAD_BYTES', None):
            self.assertFalse(appmod._exceeds_download_limit(10 ** 15))

    def test_label(self):
        self.assertEqual(appmod._size_limit_label(4096), '4 GB')
        self.assertEqual(appmod._size_limit_label(1500), '1500 MB')


class FailOpenValidateTests(unittest.TestCase):
    def _run(self, exc):
        with mock.patch.object(appmod, 'is_safe_url', lambda u: True),              mock.patch.object(appmod, 'safe_request', mock.Mock(side_effect=exc)):
            return appmod.validate_input_url('https://example.com/')

    def test_network_errors_fail_open(self):
        for exc in (appmod.requests.exceptions.Timeout('t'), appmod.requests.exceptions.SSLError('s'),
                    appmod.requests.exceptions.ConnectionError('c')):
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(self._run(exc), (True, None))

    def test_unsafe_still_rejected(self):
        self.assertFalse(self._run(appmod.UnsafeURLError('x'))[0])
        self.assertFalse(self._run(appmod.requests.exceptions.ConnectionError('BLOCKED_PEER: x'))[0])
        self.assertFalse(self._run(appmod.requests.exceptions.TooManyRedirects('x'))[0])

    def test_unsafe_input_url_rejected_without_request(self):
        self.assertFalse(appmod.validate_input_url('http://127.0.0.1/')[0])


class HostAndCorsTests(unittest.TestCase):
    def test_host_default_and_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('HOST', None)
            self.assertEqual(appmod.get_bind_host(), '0.0.0.0')
        with mock.patch.dict(os.environ, {'HOST': '127.0.0.1'}):
            self.assertEqual(appmod.get_bind_host(), '127.0.0.1')

    def test_unspecified_host(self):
        for h in ('', '::', '[::]', '0.0.0.0', '0:0:0:0:0:0:0:0', ' 0.0.0.0 '):
            with self.subTest(h=h):
                self.assertTrue(appmod.is_unspecified_host(h))
        for h in ('127.0.0.1', '192.168.1.5', 'localhost', '::1'):
            with self.subTest(h=h):
                self.assertFalse(appmod.is_unspecified_host(h))

    def test_cors_rule(self):
        with mock.patch.dict(os.environ, {'PORT': '5000', 'CORS_ORIGINS': ' https://a.example/ ,*'}):
            for o in ('http://localhost:5000', 'http://127.0.0.1:5000', 'http://192.168.1.20:5000',
                      'http://10.0.0.2:5000', 'http://172.20.1.1:5000', 'http://[::1]:5000', 'https://a.example'):
                with self.subTest(o=o):
                    self.assertTrue(appmod.is_origin_allowed(o))
            for o in ('http://evil.example', 'http://8.8.8.8:5000', 'http://172.32.0.1:5000',
                      'http://localhost:6000', 'http://192.168.1.20.evil.com:5000', 'null', '*', ''):
                with self.subTest(o=o):
                    self.assertFalse(appmod.is_origin_allowed(o))
            self.assertIn('https://a.example', appmod.get_cors_origins())
            self.assertNotIn('*', appmod.get_cors_origins())


class AccessControlTests(unittest.TestCase):
    def setUp(self):
        self.client = appmod.app.test_client()
        patcher = mock.patch.dict(os.environ, {'PORT': '5000'})
        patcher.start()
        self.addCleanup(patcher.stop)
        for k in ('ALLOW_PUBLIC_CLIENTS', 'ALLOWED_HOSTS', 'CORS_ORIGINS'):
            os.environ.pop(k, None)

    def get(self, ip='192.168.1.50', host='192.168.1.10:5000', **kw):
        return self.client.get('/api/download/status/none', base_url='http://' + host,
                               environ_overrides={'REMOTE_ADDR': ip}, **kw)

    def post(self, path='/api/download/clear_all', ip='192.168.1.50', host='192.168.1.10:5000', headers=None):
        return self.client.post(path, base_url='http://' + host, headers=headers or {},
                                environ_overrides={'REMOTE_ADDR': ip})

    def test_client_ip(self):
        self.assertEqual(self.get(ip='8.8.8.8').status_code, 403)
        self.assertEqual(self.get(ip='2606:4700:4700::1111').status_code, 403)
        for ip in ('127.0.0.1', '192.168.1.50', '10.0.0.4', '172.17.0.1', '169.254.1.1', '::1', 'fd00::5'):
            with self.subTest(ip=ip):
                self.assertNotEqual(self.get(ip=ip).status_code, 403)

    def test_forwarded_for_not_trusted(self):
        r = self.get(ip='8.8.8.8', headers={'X-Forwarded-For': '192.168.1.5'})
        self.assertEqual(r.status_code, 403)

    def test_allow_public_clients(self):
        with mock.patch.dict(os.environ, {'ALLOW_PUBLIC_CLIENTS': '1'}):
            self.assertNotEqual(self.get(ip='8.8.8.8').status_code, 403)

    def test_host_header(self):
        for h in ('evil.example.com', 'evil.example.com:5000', '8.8.8.8:5000'):
            with self.subTest(h=h):
                self.assertEqual(self.get(host=h).status_code, 403)
        for h in ('localhost:5000', '127.0.0.1:5000', '192.168.1.10:5000', 'mypc:5000', 'mypc.local', 'nas.lan',
                  'x.home.arpa', '[::1]:5000', '10.0.0.1:9999'):
            with self.subTest(h=h):
                self.assertNotEqual(self.get(host=h).status_code, 403)

    def test_allowed_hosts_env(self):
        self.assertEqual(self.get(host='dl.example.com').status_code, 403)
        with mock.patch.dict(os.environ, {'ALLOWED_HOSTS': 'dl.example.com, Other.Example.org'}):
            self.assertNotEqual(self.get(host='dl.example.com:8443').status_code, 403)
            self.assertNotEqual(self.get(host='other.example.org').status_code, 403)
            self.assertEqual(self.get(host='third.example.com').status_code, 403)

    def test_origin_csrf(self):
        self.assertEqual(self.post(headers={'Origin': 'http://evil.example'}).status_code, 403)
        self.assertEqual(self.post(headers={'Origin': 'null'}).status_code, 403)
        self.assertEqual(self.post(path='/api/download/pause/x', headers={'Origin': 'http://evil.example'}).status_code, 403)
        # Origin yok (curl) ve aynı-origin / izinli origin geçer
        self.assertNotEqual(self.post().status_code, 403)
        self.assertNotEqual(self.post(headers={'Origin': 'http://192.168.1.10:5000'}).status_code, 403)
        self.assertNotEqual(self.post(headers={'Origin': 'http://localhost:5000'}).status_code, 403)
        with mock.patch.dict(os.environ, {'ALLOWED_HOSTS': 'dl.example.com'}):
            r = self.post(host='dl.example.com:8443', headers={'Origin': 'http://dl.example.com:8443'})
            self.assertNotEqual(r.status_code, 403)


class BlockedPeerChainTests(unittest.TestCase):
    def test_chain_detection(self):
        inner = appmod._BlockedPeerError('x')
        try:
            try:
                raise inner
            except OSError as e:
                raise appmod.requests.exceptions.ConnectionError('wrapped') from e
        except appmod.requests.exceptions.ConnectionError as outer:
            self.assertTrue(appmod._has_blocked_peer(outer))
        self.assertTrue(appmod._has_blocked_peer(appmod.requests.exceptions.ConnectionError(inner)))
        self.assertFalse(appmod._has_blocked_peer(appmod.requests.exceptions.ConnectionError('plain')))

    def test_validate_rejects_without_string(self):
        exc = appmod.requests.exceptions.ConnectionError(appmod._BlockedPeerError('farklı mesaj'))
        with mock.patch.object(appmod, 'is_safe_url', return_value=True), \
                mock.patch.object(appmod, 'safe_request', side_effect=exc):
            self.assertFalse(appmod.validate_input_url('https://example.com/')[0])


if __name__ == '__main__':
    unittest.main()
