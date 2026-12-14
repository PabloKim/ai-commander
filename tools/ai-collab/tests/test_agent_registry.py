import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_registry as r


def service(name='raon', models=None, **kw):
    return {'name': name, 'display_name': name.upper(), 'models': models or ['m1'],
            'has_key': True, 'free_confirmed': True, **kw}


class RegistryTests(unittest.TestCase):
    def test_parallel_limit(self):
        self.assertEqual(r.parallel_limit({}), 4)
        for n in range(1, 9):
            self.assertEqual(r.parallel_limit({'_parallel_limit': n}), n)
        for bad in (0, 9, True, '8', None):
            self.assertEqual(r.parallel_limit({'_parallel_limit': bad}), 4)

    def test_malformed_metadata(self):
        self.assertEqual(r.build([None, {'name': 'x', 'models': 'abc'}]), {})
        self.assertEqual(len(r.build([service(model_names=[])])), 1)

    def test_id_stable_and_path_safe(self):
        a = r.api_id('some-gateway', 'org/model:free')
        self.assertTrue(r.is_api(a))
        self.assertEqual(a, r.api_id('some-gateway', 'org/model:free'))
        self.assertNotEqual(a, r.api_id('other-gateway', 'org/model:free'))
        self.assertNotEqual(a, r.api_id('some-gateway', 'org/model'))
        self.assertFalse(r.is_api('kilo'))

    def test_independent_models(self):
        reg = r.build([service(models=['m1', 'm2']), service('gateway', ['m1'])])
        self.assertEqual(len(reg), 3)
        self.assertNotIn('kilo', reg)
        self.assertEqual(set(a['model_id'] for a in reg.values()),
                         {'custom/raon/m1', 'custom/raon/m2', 'custom/gateway/m1'})

    def test_name_metadata_and_rename(self):
        p = service(route_kind='direct', model_names={'m1': 'Model One'})
        a = r.build([p]); b = r.build([{**p, 'model_names': {'m1': 'Renamed'}}])
        self.assertEqual(tuple(a), tuple(b))
        self.assertEqual(next(iter(a.values()))['name'], 'Model One')
        self.assertEqual(next(iter(b.values()))['name'], 'Renamed')

    def test_gateway_display(self):
        a = r.build([service('router', route_kind='gateway')])
        self.assertEqual(next(iter(a.values()))['name'], 'ROUTER')
        b = r.build([service('router', ['a', 'b'], route_kind='gateway')])
        self.assertEqual({x['name'] for x in b.values()}, {'ROUTER · a', 'ROUTER · b'})

    def test_no_key_or_paid_permission(self):
        a = r.build([service(), service('paid', free_confirmed=False), service('missing', has_key=False)])
        self.assertEqual(r.allowed(a, True), (r.api_id('raon', 'm1'),))
        self.assertEqual(r.allowed(a, False), ())
        self.assertEqual(r.allowed(a, True, True), ())
        b = r.build([service(), service('paid', free_confirmed=False), service('missing', has_key=False)], True)
        self.assertEqual(set(r.allowed(b, False, True)), {r.api_id('raon', 'm1'), r.api_id('paid', 'm1')})

    def test_individual_toggle_and_migration(self):
        a = r.build([service(models=['a', 'b'])]); x, y = a
        self.assertEqual(r.enabled(a, {'kilo': {'enabled': False}}), {x: False, y: False})
        self.assertEqual(r.enabled(a, {'kilo': {'enabled': False}, x: {'enabled': True}}), {x: True, y: False})
        self.assertEqual(r.enabled(a, {x: {'enabled': False}}, {y: {}}), {x: False, y: False})

    def test_migrate_then_toggle_kilo_independently(self):
        a = r.build([service(models=['a', 'b'])]); x, y = a
        settings = r.seed_settings({'kilo': {'enabled': False}}, a)
        settings['kilo']['enabled'] = True
        self.assertEqual(r.enabled(a, settings), {x: False, y: False})
        settings['kilo']['enabled'] = False
        b = r.build([service(models=['a', 'b', 'c'])]); z = r.api_id('raon', 'c')
        r.seed_settings(settings, b, new=True)
        self.assertEqual(r.enabled(b, settings), {x: False, y: False, z: True})

    def test_call_targets_and_revocation(self):
        a = r.build([service(models=['a', 'b'])]); x, y = a
        self.assertEqual(r.model_for(x, a, True), 'custom/raon/a')
        self.assertEqual(r.model_for(y, a, True), 'custom/raon/b')
        self.assertIsNone(r.model_for(x, a, False))
        self.assertIsNone(r.model_for(x, r.build([service(models=['b'])]), True))
        self.assertIsNone(r.model_for('kilo', a, True))

    def test_no_secrets_in_metadata(self):
        a = r.build([service(api_key='secret-token', base_url='https://hidden.example')])
        self.assertNotIn('secret-token', repr(a))
        self.assertNotIn('hidden.example', repr(a))


if __name__ == '__main__':
    unittest.main()
