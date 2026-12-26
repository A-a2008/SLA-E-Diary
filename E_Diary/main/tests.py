import datetime
import json
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse

from .constants import COURT_LABELS, COURT_TO_BUILDING
from .models import (
    Case, CauseListEntry, CourtLevel, DiaryEntry, Jurisdiction,
    MediationStatus, Party1Type, Party2Type, Reminder, UserProfile,
)
from .services import search_cases


def _base_case_kwargs(**overrides):
    data = {
        'jurisdiction': Jurisdiction.URBAN,
        'court_level': CourtLevel.DISTRICT,
        'court': 'city_civil',
        'court_hall': 'CCH-4',
        'floor': 1,
        'case_type': 'OS',
        'case_number': '101',
        'case_year': 2026,
        'party_1': 'Alpha',
        'party_1_type': Party1Type.PLAINTIFF,
        'party_2': 'Beta',
        'party_2_type': Party2Type.DEFENDANT,
        'representing': Party1Type.PLAINTIFF,
        'representing_parties': '1',
        'party_1_total': 1,
        'party_2_total': 1,
    }
    data.update(overrides)
    return data


class ShelfBoxIdModelTests(TestCase):
    def test_null_and_blank_save_as_none(self):
        c1 = Case.objects.create(**_base_case_kwargs(case_number='101', shelf_box_id=None))
        c2 = Case.objects.create(**_base_case_kwargs(case_number='102', shelf_box_id=''))
        c3 = Case.objects.create(**_base_case_kwargs(case_number='103', shelf_box_id='   '))
        self.assertIsNone(c1.shelf_box_id)
        self.assertIsNone(c2.shelf_box_id)
        self.assertIsNone(c3.shelf_box_id)

    def test_lowercase_auto_capitalized(self):
        c1 = Case.objects.create(**_base_case_kwargs(case_number='201', shelf_box_id='a1'))
        c2 = Case.objects.create(**_base_case_kwargs(case_number='202', shelf_box_id=' d5 '))
        self.assertEqual(c1.shelf_box_id, 'A1')
        self.assertEqual(c2.shelf_box_id, 'D5')

    def test_invalid_formats_raise_validation_error(self):
        for bad in ('1A', 'AA', 'A12', 'A', '1', '12', 'A-1', 'a 1'):
            with self.subTest(bad=bad):
                case = Case(**_base_case_kwargs(case_number='301', shelf_box_id=bad))
                with self.assertRaises(ValidationError):
                    case.full_clean()
                with self.assertRaises(ValidationError):
                    case.save()


class ShelfBoxIdViewAndSearchTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='tester', password='pw')
        self.client.force_login(self.user)
        self.existing = Case.objects.create(**_base_case_kwargs(case_number='400', shelf_box_id=None))

    def _post_data(self, **overrides):
        data = _base_case_kwargs(case_number='500')
        data.update(overrides)
        return data

    def test_new_case_allows_null(self):
        resp = self.client.post(reverse('new_case'), self._post_data(case_number='501', shelf_box_id=''))
        self.assertEqual(resp.status_code, 302)
        c = Case.objects.get(case_number='501')
        self.assertIsNone(c.shelf_box_id)

    def test_new_case_uppercases_valid_shelf_box(self):
        resp = self.client.post(reverse('new_case'), self._post_data(case_number='502', shelf_box_id='b3'))
        self.assertEqual(resp.status_code, 302)
        c = Case.objects.get(case_number='502')
        self.assertEqual(c.shelf_box_id, 'B3')

    def test_new_case_rejects_invalid_shelf_box(self):
        resp = self.client.post(reverse('new_case'), self._post_data(case_number='503', shelf_box_id='ZZ'))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Case.objects.filter(case_number='503').exists())

    def test_edit_case_add_reject_and_clear(self):
        url = reverse('edit_case', args=[self.existing.id])

        resp = self.client.post(url, self._post_data(case_number='400', shelf_box_id='d5'))
        self.assertEqual(resp.status_code, 302)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.shelf_box_id, 'D5')

        resp = self.client.post(url, self._post_data(case_number='400', shelf_box_id='99'))
        self.assertEqual(resp.status_code, 302)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.shelf_box_id, 'D5')

        resp = self.client.post(url, self._post_data(case_number='400', shelf_box_id=''))
        self.assertEqual(resp.status_code, 302)
        self.existing.refresh_from_db()
        self.assertIsNone(self.existing.shelf_box_id)

    def test_diary_entry_case_inline_update(self):
        url = reverse('diary_entry_case', args=[self.existing.id])

        resp = self.client.post(url, {'update_shelf_box': '1', 'shelf_box_id': 'c7'})
        self.assertEqual(resp.status_code, 302)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.shelf_box_id, 'C7')

        resp = self.client.post(url, {'update_shelf_box': '1', 'shelf_box_id': 'ABC'})
        self.assertEqual(resp.status_code, 302)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.shelf_box_id, 'C7')

        resp = self.client.post(url, {'update_shelf_box': '1', 'shelf_box_id': ''})
        self.assertEqual(resp.status_code, 302)
        self.existing.refresh_from_db()
        self.assertIsNone(self.existing.shelf_box_id)

    def test_search_cases_by_shelf_box_id(self):
        target = Case.objects.create(**_base_case_kwargs(case_number='600', shelf_box_id='d5'))
        results = list(search_cases(query='D5'))
        self.assertIn(target, results)
        self.assertNotIn(self.existing, results)

    def test_templates_label_is_shelf_box_only(self):
        for url in (
            reverse('new_case'),
            reverse('edit_case', args=[self.existing.id]),
            reverse('diary_entry_case', args=[self.existing.id]),
        ):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                content = resp.content.decode('utf-8')
                self.assertIn('Shelf Box', content)
                self.assertNotIn('Shelf Box ID', content)


class CauseListShelfBoxExportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='exporter', password='pw')
        self.client.force_login(self.user)
        self.test_date = datetime.date(2026, 12, 26)
        self.case_with_box = Case.objects.create(**_base_case_kwargs(case_number='701', shelf_box_id='d5'))
        self.case_without_box = Case.objects.create(**_base_case_kwargs(case_number='702', shelf_box_id=None))
        self.entry_with = CauseListEntry.objects.create(date=self.test_date, case=self.case_with_box, list_i=1)
        self.entry_without = CauseListEntry.objects.create(date=self.test_date, case=self.case_without_box, list_i=2)
        self.entry_with.sl_no = 1
        self.entry_with.stage = 'Hearing'
        self.entry_without.sl_no = 2
        self.entry_without.stage = 'Evidence'

    def test_cause_list_docx_includes_shelf_box_column(self):
        from docx import Document

        resp = self.client.get(reverse('cause_list_docx'), {'date': self.test_date.isoformat()})
        self.assertEqual(resp.status_code, 200)
        doc = Document(BytesIO(resp.content))
        self.assertGreaterEqual(len(doc.tables), 1)
        table = doc.tables[0]
        self.assertEqual(len(table.columns), 8)
        self.assertEqual(table.rows[0].cells[7].text.strip(), 'Shelf Box')
        values = {row.cells[7].text.strip() for row in table.rows[1:]}
        self.assertIn('D5', values)
        self.assertIn('—', values)

    def test_cause_list_pdf_and_template_include_shelf_box(self):
        resp = self.client.get(reverse('cause_list_pdf'), {'date': self.test_date.isoformat()})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertTrue(resp.content.startswith(b'%PDF'))

        html = render_to_string('main/cause_list_pdf.html', {
            'building_groups': [('family_court', [self.entry_with, self.entry_without])],
            'date_obj': self.test_date,
            'court_labels': COURT_LABELS,
            'court_to_building': COURT_TO_BUILDING,
            'court_hall_incharges': {},
            'judges_on_leave': {},
            'judges_on_leave_labels': [],
            'not_to_be_taken': [],
            'family_further_dates': {'CCH-4': ['01 Jan 2027']},
        })
        self.assertIn('Shelf Box', html)
        self.assertIn('D5', html)
        self.assertIn('colspan="8"', html)

    def test_cause_list_web_page_includes_shelf_box(self):
        resp = self.client.get(reverse('cause_list'), {'date': self.test_date.isoformat()})
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode('utf-8')
        self.assertIn('Shelf Box', content)
        self.assertIn('D5', content)
        self.assertNotIn('Shelf Box ID', content)


class TelegramWorkerApiTests(TestCase):
    TOKEN = 'test-secret-token'

    def setUp(self):
        self.user = User.objects.create_user(username='adv1', first_name='Aryan', last_name='SLA', password='pw')
        self.profile = UserProfile.objects.create(user=self.user, role='advocate', telegram_code='123456')
        self.case1 = Case.objects.create(**_base_case_kwargs(case_number='801', party_1='Rama', party_2='Shama'))
        self.case2 = Case.objects.create(**_base_case_kwargs(case_number='802', party_1='Rama Devi', party_2='Kumar'))
        self.headers = {'HTTP_AUTHORIZATION': f'Bearer {self.TOKEN}'}

    def _post_json(self, url_name, body, headers=None):
        return self.client.post(
            reverse(url_name),
            data=json.dumps(body),
            content_type='application/json',
            **(self.headers if headers is None else headers),
        )

    @patch('main.api.API_TOKEN', TOKEN)
    def test_auth_required(self):
        resp = self.client.get(reverse('api_telegram_user'), {'chat_id': '999'})
        self.assertEqual(resp.status_code, 401)

    @patch('main.api.API_TOKEN', TOKEN)
    def test_user_lookup_and_link(self):
        resp = self.client.get(reverse('api_telegram_user'), {'chat_id': '999111'}, **self.headers)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()['linked'])

        bad = self._post_json('api_telegram_link', {'chat_id': '999111', 'code': '000000'})
        self.assertEqual(bad.status_code, 404)

        ok = self._post_json('api_telegram_link', {'chat_id': '999111', 'code': '123456'})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.json()['ok'])
        self.assertEqual(ok.json()['username'], 'adv1')

        resp = self.client.get(reverse('api_telegram_user'), {'chat_id': '999111'}, **self.headers)
        self.assertTrue(resp.json()['linked'])
        self.assertEqual(resp.json()['username'], 'adv1')

    @patch('main.api.API_TOKEN', TOKEN)
    def test_match_case_exact_ambiguous_none(self):
        r_exact = self._post_json('api_telegram_match_case', {
            'case_type': 'OS', 'case_number': '801', 'case_year': 2026,
        })
        self.assertEqual(r_exact.json()['status'], 'exact')
        self.assertEqual(r_exact.json()['cases'][0]['id'], self.case1.id)

        r_amb = self._post_json('api_telegram_match_case', {
            'case_number': '80', 'party_1': 'Rama',
        })
        self.assertEqual(r_amb.json()['status'], 'ambiguous')
        self.assertEqual(len(r_amb.json()['cases']), 2)

        r_none = self._post_json('api_telegram_match_case', {
            'case_type': 'WP', 'case_number': '9999', 'case_year': 2026,
        })
        self.assertEqual(r_none.json()['status'], 'none')

    @patch('main.api.API_TOKEN', TOKEN)
    def test_commit_diary_entry_idempotent_and_dual_mediation(self):
        self.profile.telegram_chat_id = '777'
        self.profile.save()

        payload = {
            'previous_date': '20-12-2026',
            'next_date': '15-01-2027',
            'mediation_next_date': '05-01-2027',
            'business': 'Referred to mediation.',
            'stage': 'Mediation',
            'is_mediation': False,
        }
        r1 = self._post_json('api_telegram_commit', {
            'chat_id': '777', 'update_id': 5001, 'action': 'diary_entry',
            'case_id': self.case1.id, 'payload': payload,
        })
        self.assertEqual(r1.status_code, 200)
        d1 = r1.json()
        self.assertTrue(d1['ok'])
        self.assertTrue(d1['dual_mediation'])
        self.assertEqual(DiaryEntry.objects.filter(case=self.case1).count(), 2)
        self.case1.refresh_from_db()
        self.assertEqual(self.case1.mediation_status, MediationStatus.REFERRED)

        r_dup = self._post_json('api_telegram_commit', {
            'chat_id': '777', 'update_id': 5001, 'action': 'diary_entry',
            'case_id': self.case1.id, 'payload': payload,
        })
        self.assertTrue(r_dup.json().get('duplicate'))
        self.assertEqual(DiaryEntry.objects.filter(case=self.case1).count(), 2)

    @patch('main.api.API_TOKEN', TOKEN)
    def test_commit_advance_and_cnr(self):
        self.profile.telegram_chat_id = '778'
        self.profile.save()
        DiaryEntry.objects.create(
            case=self.case1, entry_type='business',
            previous_date=datetime.date(2026, 12, 1),
            next_date=datetime.date(2027, 1, 10),
            court='City Civil', court_hall='CCH-4', floor=1,
            case_number_display='OS/801/2026', representing='Plaintiff',
            stage='Hearing', business='Old biz', advocate=self.user,
        )

        r_adv = self._post_json('api_telegram_commit', {
            'chat_id': '778', 'update_id': 6001, 'action': 'advance',
            'case_id': self.case1.id,
            'payload': {'next_date': '02-01-2027', 'business': 'Preponed', 'stage': 'Arguments'},
        })
        self.assertEqual(r_adv.status_code, 200)
        self.assertEqual(r_adv.json()['next_date'], '02-01-2027')

        r_cnr = self._post_json('api_telegram_commit', {
            'chat_id': '778', 'update_id': 6002, 'action': 'cnr',
            'case_id': self.case1.id,
            'payload': {'cnr': 'kabc010299112025'},
        })
        self.assertEqual(r_cnr.status_code, 200)
        self.assertTrue(r_cnr.json()['matched'])
        self.case1.refresh_from_db()
        self.assertEqual(self.case1.cnr, 'KABC010299112025')
        self.assertEqual(self.case1.ecourts_status, 'pending')

    @patch('main.api.API_TOKEN', TOKEN)
    def test_reminder_create_due_and_mark_sent(self):
        self.profile.telegram_chat_id = '779'
        self.profile.save()
        entry = DiaryEntry.objects.create(
            case=self.case1, entry_type='business',
            previous_date=datetime.date.today(),
            next_date=datetime.date.today() + datetime.timedelta(days=10),
            court='City Civil', court_hall='CCH-4', floor=1,
            case_number_display='OS/801/2026', representing='Plaintiff',
            stage='Hearing', business='Biz', advocate=self.user,
        )

        r_create = self._post_json('api_telegram_reminder', {
            'chat_id': '779', 'diary_entry_id': entry.id,
            'task': 'Prepare arguments', 'frequency': 'daily',
            'ramp_up': True, 'start_on': datetime.date.today().strftime('%d-%m-%Y'),
        })
        self.assertEqual(r_create.status_code, 200)
        rem_id = r_create.json()['reminder_id']

        r_due = self._post_json('api_telegram_due_reminders', {'force': True})
        self.assertEqual(r_due.status_code, 200)
        ids = [m['reminder_id'] for m in r_due.json()['messages']]
        self.assertIn(rem_id, ids)

        r_mark = self._post_json('api_telegram_reminders_sent', {'ids': [rem_id]})
        self.assertEqual(r_mark.status_code, 200)
        self.assertEqual(r_mark.json()['count'], 1)
        self.assertIsNotNone(Reminder.objects.get(id=rem_id).last_sent_at)

