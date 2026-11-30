"""TLS policy regressions with real SSL contexts and an isolated synthetic test CA."""
import json
import os
from pathlib import Path
import ssl
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import update_check as u

CA=Path(__file__).with_name('fixtures')/'update-check-test-ca.pem'
NATIVE_CREATE_DEFAULT_CONTEXT=ssl.create_default_context


class UpdateTLS(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ);env.start();self.addCleanup(env.stop)
        for key in ('SSL_CERT_FILE','SSL_CERT_DIR'):os.environ.pop(key,None)
        self.context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.factory=self.mocked(patch.object(u.ssl,'create_default_context',return_value=self.context))
        self.paths=NS(cafile=None,capath=None)
        self.mocked(patch.object(u.ssl,'get_default_verify_paths',return_value=self.paths))
        self.where=Mock(return_value=str(CA))
        self.mocked(patch.dict(sys.modules,certifi=NS(where=self.where)))

    def mocked(self,patcher):
        result=patcher.start();self.addCleanup(patcher.stop);return result

    def test_empty_default_store_loads_real_test_ca_without_weakening_tls(self):
        before=dict(os.environ)
        context=u.ssl_context()
        self.assertIs(context,self.context);self.assertEqual(context.cert_store_stats()['x509_ca'],1)
        self.assertEqual(context.verify_mode,ssl.CERT_REQUIRED);self.assertTrue(context.check_hostname)
        self.assertEqual(dict(os.environ),before);self.where.assert_called_once_with()
        self.factory.assert_called_once_with()

    def test_populated_system_store_is_kept_without_importing_certifi(self):
        self.context.load_verify_locations(cafile=str(CA));before=self.context.get_ca_certs(binary_form=True)
        with patch.dict(sys.modules,certifi=None):self.assertIs(u.ssl_context(),self.context)
        self.assertEqual(self.context.get_ca_certs(binary_form=True),before);self.where.assert_not_called()

    def test_explicit_cafile_is_loaded_by_real_default_context(self):
        os.environ['SSL_CERT_FILE']=str(CA)
        before=dict(os.environ)
        with patch.object(u.ssl,'create_default_context',side_effect=NATIVE_CREATE_DEFAULT_CONTEXT):
            context=u.ssl_context()
        self.assertEqual(context.cert_store_stats()['x509_ca'],1)
        self.assertEqual(context.verify_mode,ssl.CERT_REQUIRED);self.assertTrue(context.check_hostname)
        self.where.assert_not_called();self.assertEqual(dict(os.environ),before)

    def test_existing_non_ca_trust_entry_is_preserved(self):
        context=Mock(spec=ssl.SSLContext)
        context.cert_store_stats.return_value=dict(x509=1,x509_ca=0,crl=0)
        with patch.object(u.ssl,'create_default_context',return_value=context):
            self.assertIs(u.ssl_context(),context)
        self.where.assert_not_called();context.load_verify_locations.assert_not_called()

    def test_existing_crl_configuration_is_not_silently_augmented(self):
        context=Mock(spec=ssl.SSLContext)
        context.cert_store_stats.return_value=dict(x509=0,x509_ca=0,crl=1)
        with patch.object(u.ssl,'create_default_context',return_value=context):
            self.assertIs(u.ssl_context(),context)
        self.where.assert_not_called();context.load_verify_locations.assert_not_called()

    def test_lazy_system_capath_is_not_mistaken_for_empty_configuration(self):
        self.paths.capath='/configured/system/capath'
        self.assertEqual(self.context.cert_store_stats()['x509_ca'],0)
        self.assertIs(u.ssl_context(),self.context);self.where.assert_not_called()

    def test_configured_default_cafile_is_respected_even_before_ca_projection(self):
        self.paths.cafile=str(CA)
        self.assertIs(u.ssl_context(),self.context);self.where.assert_not_called()

    def test_missing_certifi_with_no_trust_is_controlled_before_request(self):
        with patch.dict(sys.modules,certifi=None),patch.object(u.http.client,'HTTPSConnection') as connection:
            with self.assertRaises(u.CheckError) as caught:u.fetch_release()
        self.assertEqual(str(caught.exception),'ca_unavailable');connection.assert_not_called()
        self.assertEqual(self.context.verify_mode,ssl.CERT_REQUIRED);self.assertTrue(self.context.check_hostname)

    def test_broken_certifi_bundle_is_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'empty.pem';path.write_bytes(b'');self.where.return_value=str(path)
            with self.assertRaises(u.CheckError) as caught:u.ssl_context()
        self.assertEqual(str(caught.exception),'ca_unavailable')
        self.assertEqual(self.context.verify_mode,ssl.CERT_REQUIRED);self.assertTrue(self.context.check_hostname)

    def test_missing_bundle_is_fail_closed(self):
        self.where.return_value=str(CA.with_name('not-present.pem'))
        with self.assertRaises(u.CheckError):u.ssl_context()

    def test_wrong_bundle_type_is_controlled(self):
        self.where.return_value=None
        with self.assertRaises(u.CheckError):u.ssl_context()

    def test_certifi_where_error_is_controlled(self):
        self.where.side_effect=OSError('private path must not leak')
        with self.assertRaises(u.CheckError) as caught:u.ssl_context()
        self.assertEqual(str(caught.exception),'ca_unavailable')

    def test_certificate_failure_does_not_retry_or_switch_trust(self):
        self.context.load_verify_locations(cafile=str(CA))
        connection=Mock();connection.request.side_effect=ssl.SSLCertVerificationError(1,'untrusted certificate')
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'plugin.json').write_text(json.dumps(dict(name='dosuti-mentor',version='1.0.3')))
            with patch.object(u.http.client,'HTTPSConnection',return_value=connection) as factory:
                value=u.check(root)
        self.assertEqual(value['status'],'check_failed');self.assertIsNone(value['update_available'])
        factory.assert_called_once();self.where.assert_not_called();self.factory.assert_called_once_with()
        connection.request.assert_called_once();connection.close.assert_called_once()
        self.assertTrue(factory.call_args.kwargs['context'].check_hostname)
        self.assertEqual(factory.call_args.kwargs['context'].verify_mode,ssl.CERT_REQUIRED)

    def test_peer_rejection_after_certifi_load_does_not_retry(self):
        connection=Mock();connection.request.side_effect=ssl.SSLCertVerificationError(1,'peer certificate rejected')
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'plugin.json').write_text(json.dumps(dict(name='dosuti-mentor',version='1.0.3')))
            with patch.object(u.http.client,'HTTPSConnection',return_value=connection) as factory:
                value=u.check(root)
        self.assertEqual(value['status'],'check_failed');self.assertEqual(value['reason'],'network_error')
        self.assertIsNone(value['update_available']);factory.assert_called_once()
        self.where.assert_called_once_with();self.factory.assert_called_once_with()
        connection.request.assert_called_once();connection.close.assert_called_once()
        self.assertEqual(self.context.cert_store_stats()['x509_ca'],1)
        self.assertEqual(self.context.verify_mode,ssl.CERT_REQUIRED);self.assertTrue(self.context.check_hostname)

    def test_missing_certifi_error_is_diagnostic_not_no_update(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'plugin.json').write_text(json.dumps(dict(name='dosuti-mentor',version='1.0.3')))
            with patch.dict(sys.modules,certifi=None):value=u.check(root)
        self.assertEqual(value['status'],'check_failed');self.assertEqual(value['reason'],'ca_unavailable')
        self.assertIsNone(value['latest_version']);self.assertIsNone(value['update_available'])


def override_case(key,value):
    def test(self):
        os.environ[key]=value
        self.assertIs(u.ssl_context(),self.context)
        self.where.assert_not_called()
        self.assertEqual(os.environ[key],value)
    return test

for key in ('SSL_CERT_FILE','SSL_CERT_DIR'):
    for suffix,value in [('explicit','/explicit/user/ca'),('empty','')]:
        setattr(UpdateTLS,'test_respects_'+key.lower()+'_'+suffix,override_case(key,value))
