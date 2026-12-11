import socket
import ssl
import unittest
from unittest.mock import patch
from urllib.error import URLError

from app.collector.node_agent import NodeClient, AgentError
from app.collector.diagnostics import error_fields, transport_reason
from app.collector.scheduler import retry_delay


class TransportRecoveryTests(unittest.TestCase):
    def test_safe_classification(self):
        for error, expected in ((socket.gaierror(-2, 'secret-host'), 'DNS_FAILURE'),
                                (TimeoutError('secret'), 'CONNECT_TIMEOUT'),
                                (ssl.SSLCertVerificationError(1, 'secret'), 'TLS_CERTIFICATE_FAILED'),
                                (ConnectionResetError(10054, 'secret'), 'CONNECTION_RESET')):
            self.assertEqual(transport_reason(URLError(error)), expected)
        self.assertEqual(transport_reason(URLError('https://token@private')), 'TRANSPORT_UNKNOWN')

    @patch('app.collector.node_agent.time.sleep')
    def test_actual_client_retry_keeps_safe_reason(self, sleep):
        client = NodeClient('https://api.example', 'node-1', 'a' * 43)
        with patch.object(client.opener, 'open', side_effect=URLError(socket.gaierror(-2, 'secret'))) as call:
            with self.assertRaises(AgentError) as caught:
                client.call('/config')
        self.assertEqual(call.call_count, 3)
        self.assertEqual(str(caught.exception), 'API_UNAVAILABLE')
        self.assertEqual(error_fields(caught.exception), {'operation': 'config', 'transportReason': 'DNS_FAILURE'})

    @patch('app.collector.scheduler.random.uniform', return_value=5)
    def test_only_transient_api_retries_cap_at_35_seconds(self, uniform):
        for code in ('API_UNAVAILABLE', 'API_HTTP_500', 'API_HTTP_502', 'API_HTTP_503', 'API_HTTP_504'):
            self.assertEqual(retry_delay(code, 100), 35)
            self.assertEqual(retry_delay(code, 1), 15)
        for code in ('API_HTTP_401', 'API_HTTP_429', 'API_RETRY_LATER', 'RECOVERY_COOLDOWN', 'WORKER_FAILED'):
            self.assertEqual(retry_delay(code, 100), 300)


if __name__ == '__main__':
    unittest.main()
