from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sync.sync.service.execution import scripted
from sync.sync.service.execution.script_support import fingerprint, record_key
from sync.tests.test_runtime_execution import _has_frappe_site_context
from sync.tests.test_scripted_processing import config

JOURNAL_SCRIPT = """
hash = helpers.fingerprint(frappe_payload)
if state.get('hash') == hash:
    action = 'skip'
elif not frappe_payload.get('accounts'):
    action = 'reverse' if existing_documents else 'skip'
else:
    action = 'replace' if existing_documents else 'create'
result = {'action': action, 'submit': True, 'state': {'hash': hash}}
"""


SCRIPT = """
hash = helpers.fingerprint(frappe_payload)
action = 'skip' if state.get('hash') == hash else 'create'
result = {'action': action, 'state': {'hash': hash}}
"""


class _ScriptedProcessingDatabaseCase(IntegrationTestCase):
	target_doctype = "ToDo"
	match_field = "description"
	fields = (("description", "id"), ("date", "date"), ("priority", "priority"))
	processing_script = SCRIPT

	def setUp(self):
		super().setUp()
		self.enterContext(patch("sync.sync.service.config_access.server_script_enabled", return_value=True))
		self.enterContext(patch("frappe.utils.safe_exec.is_safe_exec_enabled", return_value=True))
		suffix = frappe.generate_hash(length=8)
		self.savepoint = "scripted_" + suffix
		frappe.db.savepoint(self.savepoint)
		self.addCleanup(frappe.db.rollback, save_point=self.savepoint)
		partner = frappe.get_doc(
			{
				"doctype": "Sync Partner",
				"partner_name": "Script test " + suffix,
				"partner_type": "mssql",
				"host": "localhost",
				"database_name": "test",
				"username": "test",
			}
		).insert()
		self.definition = frappe.get_doc(
			{
				"doctype": "Sync Definition",
				"title": "Script test " + suffix,
				"partner": partner.name,
				"sync_type": "Frappe <- Partner",
				"doctype_name": self.target_doctype,
				"frequency_cron": "0 0 1 1 *",
				"enabled": 0,
				"table_name": "source",
				"use_last_sync_date": 0,
				"match_fields": [{"frappe_field": self.match_field}],
				"field_mapping": [
					{
						"frappe_field": self.match_field,
						"partner_field": "id",
						"direction": "Frappe <- Partner",
					}
				],
			}
		).insert()
		mapping = {
			field: {"partner_field": source, "direction": "Frappe <- Partner"}
			for field, source in self.fields
		}
		self.config = config(
			name=self.definition.name,
			doctype=self.target_doctype,
			match_fields=[self.match_field],
			mapping=mapping,
			record_processing_script=self.processing_script,
		)
		self.ident = "scripted " + suffix

	def record(self, amount):
		return {
			"id": self.ident,
			"date": frappe.utils.nowdate(),
			"priority": "High" if amount >= 20 else "Medium",
		}

	def transition(self, amount, expected):
		record = self.record(amount)
		plan = scripted.plan_record(self.config, record)
		self.assertEqual(plan["action"], expected)
		return scripted.apply_plan(self.config, plan)


@unittest.skipUnless(_has_frappe_site_context(), "requires Frappe site context")
class TestScriptedProcessingDatabase(_ScriptedProcessingDatabaseCase):
	def test_preview_reads_all_records_and_writes_nothing(self):
		from types import SimpleNamespace

		from sync.sync.service.models import SyncContext

		records = [
			self.record(10),
			{**self.record(20), "id": self.ident + " second"},
			{**self.record(30), "id": self.ident + " last", "bad": True},
		]
		cfg = replace(
			self.config,
			record_processing_script=self.processing_script
			+ "\nif partner_record.get('bad'):\n    result = {'action': 'error', 'message': 'late error'}",
		)
		reads = []

		def batches(**kwargs):
			reads.append(1)
			yield records

		before = {
			dt: frappe.db.count(dt) for dt in ("Sync Record State", self.target_doctype, "Sync Run Item")
		}
		result = scripted.run_scripted(
			cfg,
			SimpleNamespace(iter_record_batches=batches),
			SyncContext(config=self.config, dry_run=True, last_successful_sync=None),
			preview_limit=1,
		)
		self.assertEqual(result["created_count"], 2)
		self.assertEqual(len(result["actions"]), 1)
		self.assertEqual(result["error_count"], 1)
		self.assertEqual(result["actions"][0]["result"]["action"], "error")
		self.assertEqual(len(reads), 2)
		self.assertEqual(before, {dt: frappe.db.count(dt) for dt in before})

	def test_unchanged_audit_suppression_keeps_counts_and_never_hides_warnings(self):
		from types import SimpleNamespace

		from sync.sync.service.models import SyncContext

		original = self.transition(10, "create")[0]
		record = self.record(10)
		cfg = replace(
			self.config, record_processing_script=self.processing_script + "\nresult['log_unchanged'] = False"
		)
		connector = SimpleNamespace(iter_record_batches=lambda **kwargs: iter([[record]]))
		context = SyncContext(config=cfg, dry_run=True, last_successful_sync=None)
		with patch.object(scripted.audit, "_register_and_log") as log:
			result = scripted.run_scripted(cfg, connector, context)
			self.assertEqual(result["skipped_count"], 1)
			log.assert_not_called()
		record["_sync"] = {"warnings": ["fallback"]}
		key = record_key(cfg, record)
		old = scripted.load_state(cfg, key)
		scripted.persist_state(cfg, key, record, {}, old["state"], [original], old["revision"] + 1)
		with patch.object(scripted.audit, "_register_and_log") as log:
			scripted.run_scripted(cfg, connector, context)
			log.assert_called_once()
			self.assertIn("fallback", log.call_args.kwargs["message"])

	def test_definition_rename_cannot_orphan_processing_state(self):
		self.transition(10, "create")
		with self.assertRaisesRegex(frappe.ValidationError, "renamed"):
			self.definition.before_rename(self.definition.name, self.definition.name + " renamed")

	def test_projection_survives_yaml_roundtrip(self):
		import yaml

		from sync.sync.service import configuration, yaml_io

		self.definition.record_processing_script = self.processing_script
		self.definition.record_processing_document_fields = []
		self.definition.save()
		payload = yaml.safe_load(yaml_io.export_sync_definition_yaml(self.definition.name))
		doc = frappe.get_doc(payload["sync_definition"])
		self.assertEqual(configuration._build_definition_config(doc).record_processing_document_fields, [])

	def test_missing_states_and_aliases_use_one_match_lookup_per_batch(self):
		records = [{**self.record(10), "id": self.ident + str(i)} for i in range(25)]
		records[0]["_sync"] = {"aliases": [{"id": self.ident + "alias"}]}
		with patch.object(
			scripted.sources,
			"_load_frappe_match_candidates",
			wraps=scripted.sources._load_frappe_match_candidates,
		) as lookup:
			batch, states, documents = next(scripted.prepared_batches(self.config, records))
			for record in batch:
				plan = scripted.plan_record(self.config, record, state_cache=states, document_cache=documents)
				self.assertEqual(plan["action"], "create")
			lookup.assert_called_once()
			self.assertEqual(len(lookup.call_args.args[1]), 26)

	def test_keys_are_reused_for_planning_and_aliases_and_scoped_to_each_batch(self):
		records = [{**self.record(10), "id": self.ident + str(i)} for i in range(201)]
		records[0]["_sync"] = {"aliases": [{"id": self.ident + "alias"}]}
		cfg = replace(self.config, batch_size=100, record_processing_document_fields=[])
		resolve = scripted.RecordKeyResolver.__call__
		calls = []

		def counted(resolver, record):
			calls.append(id(record))
			return resolve(resolver, record)

		with (
			patch.object(scripted.RecordKeyResolver, "__call__", counted),
			patch.object(scripted, "record_key", side_effect=AssertionError("unexpected key recomputation")),
		):
			previous_cache = None
			for batch, states, documents in scripted.prepared_batches(cfg, records):
				self.assertIsNot(states.record_keys, previous_cache)
				self.assertLessEqual(len(states.record_keys), 101)
				previous_cache = states.record_keys
				for record in batch:
					plan = scripted.plan_record(cfg, record, state_cache=states, document_cache=documents)
					self.assertEqual(plan["key"], scripted.cached_record_key(cfg, record, states))
		self.assertEqual(len(calls), 202)
		self.assertEqual(len(set(calls)), 202)

	def test_scoped_state_scan_includes_existing_primary_and_alias_keys(self):
		keys = []
		for source_id in ("2030-1", "2031-2", "2031-3", "2032-4"):
			record = {"id": source_id}
			key = record_key(self.config, record)
			state = {"alias_of": keys[1]} if source_id == "2031-3" else {}
			scripted.persist_state(self.config, key, record, {}, state, [], 1)
			keys.append(key)
		cfg = replace(self.config, state_key_prefixes=('["2031-', '["2032-'))
		self.assertEqual({row.record_key for row in scripted.iter_states(cfg)}, set(keys[1:]))
		seen = {keys[1]}
		actual = {row.record_key for row in scripted.iter_states(cfg, seen)}
		with patch.object(frappe.db, "has_index", return_value=False):
			self.assertEqual({row.record_key for row in scripted.iter_states(cfg, seen)}, actual)
		self.assertEqual(actual, set(keys[2:]))

	def test_missing_source_scan_loads_details_only_for_unseen_states(self):
		from types import SimpleNamespace

		from sync.sync.service.models import SyncContext

		original = self.transition(10, "create")[0]
		seen = {record_key(self.config, self.record(10))}
		missing_record = {**self.record(10), "id": self.ident + "missing"}
		missing_key = record_key(self.config, missing_record)
		scripted.persist_state(self.config, missing_key, missing_record, {}, {}, [original], 1)
		alias_record = {"id": self.ident + "orphan-alias"}
		alias_key = record_key(self.config, alias_record)
		scripted.persist_state(self.config, alias_key, alias_record, {}, {"alias_of": missing_key}, [], 1)
		expected = [row for row in scripted.iter_states(self.config) if row.record_key not in seen]
		with patch.object(frappe, "get_all", wraps=frappe.get_all) as queries:
			actual = list(scripted.iter_states(self.config, seen))
		self.assertEqual(actual, expected)
		detail_queries = [call for call in queries.call_args_list if "state" in call.kwargs["fields"]]
		self.assertEqual(len(detail_queries), 1)
		self.assertEqual(len(detail_queries[0].kwargs["filters"]["name"][1]), 2)
		self.assertEqual(
			[row.record_key for row in actual if not scripted.decode(row.state, {}).get("alias_of")],
			[missing_key],
		)
		with patch.object(frappe, "get_all", wraps=frappe.get_all) as queries:
			self.assertEqual(list(scripted.iter_states(self.config, seen | {missing_key, alias_key})), [])
		self.assertTrue(
			all(call.kwargs["fields"] == ["name", "record_key"] for call in queries.call_args_list)
		)
		before = frappe.db.count(self.target_doctype)
		result = scripted.run_scripted(
			self.config,
			SimpleNamespace(iter_record_batches=lambda **kwargs: iter([[self.record(10)]])),
			SyncContext(config=self.config, dry_run=True, last_successful_sync=None),
			preview_limit=10,
		)
		self.assertEqual(result["error_count"], 1)
		self.assertEqual(result["skipped_count"], 1)
		self.assertEqual(result["actions"][0]["result"]["record_key"], missing_key)
		self.assertEqual(frappe.db.count(self.target_doctype), before)


@unittest.skipUnless(_has_frappe_site_context(), "requires Frappe site context")
class TestScriptedProcessingERPNextDatabase(_ScriptedProcessingDatabaseCase):
	target_doctype = "Journal Entry"
	match_field = "user_remark"
	fields = (
		("user_remark", "id"),
		("company", "company"),
		("posting_date", "posting_date"),
		("accounts", "accounts"),
	)
	processing_script = JOURNAL_SCRIPT

	@classmethod
	def setUpClass(cls):
		if "erpnext" not in frappe.get_installed_apps():
			raise unittest.SkipTest("requires ERPNext")
		for doctype in (
			"Journal Entry",
			"Journal Entry Account",
			"GL Entry",
			"Company",
			"Account",
			"Cost Center",
		):
			if not frappe.db.table_exists(doctype):
				raise unittest.SkipTest(f"requires ERPNext DocType: {doctype}")
		if not frappe.get_meta("Journal Entry").has_field("reversal_of"):
			raise unittest.SkipTest("requires Journal Entry reversal support")
		for doctype, name in (
			("Company", "_Test Company"),
			("Account", "Cash - _TC"),
			("Account", "Earnest Money - _TC"),
			("Cost Center", "Main - _TC"),
		):
			if not frappe.db.exists(doctype, name):
				raise unittest.SkipTest(f"requires ERPNext accounting fixture: {doctype} {name}")
		super().setUpClass()

	def record(self, amount):
		return {
			"id": self.ident,
			"company": "_Test Company",
			"posting_date": frappe.utils.nowdate(),
			"accounts": (
				[]
				if not amount
				else [
					{
						"account": "Cash - _TC",
						"debit_in_account_currency": amount,
						"cost_center": "Main - _TC",
					},
					{
						"account": "Earnest Money - _TC",
						"credit_in_account_currency": amount,
						"cost_center": "Main - _TC",
					},
				]
			),
		}

	def test_actual_journal_revisions_repeat_reverse_restore_and_state_name(self):
		original = self.transition(10, "create")[0]
		key = record_key(self.config, self.record(10))
		self.assertTrue(frappe.db.exists("Sync Record State", scripted.state_name(self.config, key)))
		revision = scripted.load_state(self.config, key)["revision"]
		self.assertEqual(self.transition(10, "skip"), [original])
		self.assertEqual(scripted.load_state(self.config, key)["revision"], revision)
		updated = self.transition(20, "replace")[0]
		restored = self.transition(10, "replace")[0]
		self.assertEqual(len({original, updated, restored}), 3)
		self.assertEqual(self.transition(0, "reverse"), [])
		self.assertEqual(self.transition(0, "skip"), [])
		self.transition(10, "create")
		self.assertEqual(
			frappe.db.count(
				"Journal Entry", {"reversal_of": ["in", [original, updated, restored]], "docstatus": 1}
			),
			3,
		)
		# Net ledger effect is the current revision, even after A -> B -> A -> empty -> A.
		entries = frappe.get_all("Journal Entry", filters={"user_remark": self.ident}, pluck="name")
		entries += frappe.get_all("Journal Entry", filters={"reversal_of": ["in", entries]}, pluck="name")
		ledger = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": ["in", entries], "account": "Cash - _TC", "is_cancelled": 0},
			fields=["debit", "credit"],
		)
		self.assertEqual(sum(r.debit - r.credit for r in ledger), 10)
		batch, states, documents = next(scripted.prepared_batches(self.config, [self.record(10)]))
		self.assertEqual(
			scripted.plan_record(self.config, batch[0], state_cache=states, document_cache=documents)[
				"action"
			],
			"skip",
		)

	def test_absorbed_group_reverses_both_current_documents_and_owns_alias(self):
		first = self.transition(10, "create")[0]
		other = {**self.record(20), "id": self.ident + " other"}
		second = scripted.apply_plan(self.config, scripted.plan_record(self.config, other))[0]
		merged = {**self.record(30), "_sync": {"aliases": [{"id": other["id"]}]}}
		plan = scripted.plan_record(self.config, merged)
		self.assertEqual(set(plan["documents"]), {first, second})
		scripted.apply_plan(self.config, plan)
		self.assertEqual(
			frappe.db.count("Journal Entry", {"reversal_of": ["in", [first, second]], "docstatus": 1}), 2
		)
		alias = scripted.load_state(self.config, record_key(self.config, other))
		self.assertEqual(alias["state"]["alias_of"], record_key(self.config, merged))
		with self.assertRaisesRegex(frappe.ValidationError, "split"):
			scripted.plan_record(self.config, other)

	def test_external_reversal_is_detected_on_unchanged_source(self):
		original = self.transition(10, "create")[0]
		scripted.writes._reverse_journal_entry(source_name=original, posting_date=frappe.utils.nowdate())
		with self.assertRaisesRegex(frappe.ValidationError, "outside the sync"):
			scripted.plan_record(self.config, self.record(10))

	def test_projection_keeps_plans_and_avoids_child_queries(self):
		original = self.transition(10, "create")[0]
		record = self.record(10)
		full = scripted.plan_record(self.config, record)
		cfg = replace(self.config, record_processing_document_fields=[])
		with patch.object(frappe, "get_all", wraps=frappe.get_all) as queries:
			batch, states, documents = next(scripted.prepared_batches(cfg, [record]))
			projected = scripted.plan_record(cfg, batch[0], state_cache=states, document_cache=documents)
			self.assertNotIn("Journal Entry Account", [call.args[0] for call in queries.call_args_list])
		self.assertEqual(projected["action"], full["action"])
		self.assertEqual(projected["state"], full["state"])
		self.assertNotIn("accounts", projected["existing"][0])
		self.assertEqual(projected["documents"], [original])
		with patch.object(frappe, "get_all", wraps=frappe.get_all) as queries:
			_, _, with_accounts = next(
				scripted.prepared_batches(
					replace(cfg, record_processing_document_fields=["accounts"]), [record]
				)
			)
			self.assertEqual(len(with_accounts[original]["accounts"]), 2)
			self.assertIn("Journal Entry Account", [call.args[0] for call in queries.call_args_list])
			self.assertNotIn("Tax Withholding Entry", [call.args[0] for call in queries.call_args_list])
		scripted.writes._reverse_journal_entry(source_name=original, posting_date=frappe.utils.nowdate())
		batch, states, documents = next(scripted.prepared_batches(cfg, [record]))
		with self.assertRaisesRegex(frappe.ValidationError, "outside the sync"):
			scripted.plan_record(cfg, batch[0], state_cache=states, document_cache=documents)

	def test_unordered_reversal_lookup_preserves_status_checks(self):
		original = self.transition(10, "create")[0]
		scripted.writes._reverse_journal_entry(source_name=original, posting_date=frappe.utils.nowdate())
		reversal = frappe.db.get_value("Journal Entry", {"reversal_of": original}, "name")
		names = [original] + [f"absent-reversal-target-{i}" for i in range(1000)]
		query = scripted.journal_reversal_query(names)
		cfg = replace(self.config, record_processing_document_fields=[])
		for status in [0, 1, 2]:
			with self.subTest(docstatus=status):
				frappe.db.set_value("Journal Entry", reversal, "docstatus", status)
				expected = frappe.get_all(
					"Journal Entry",
					filters={"reversal_of": ["in", names], "docstatus": ["!=", 2]},
					fields=["reversal_of"],
				)
				self.assertEqual(query.run(as_dict=True), expected)
				batch, states, documents = next(scripted.prepared_batches(cfg, [self.record(10)]))
				if status == 2:
					self.assertEqual(
						scripted.plan_record(cfg, batch[0], state_cache=states, document_cache=documents)[
							"action"
						],
						"skip",
					)
				else:
					with self.assertRaisesRegex(frappe.ValidationError, "outside the sync"):
						scripted.plan_record(cfg, batch[0], state_cache=states, document_cache=documents)

	def test_failed_real_replacement_rolls_back_ledger_and_state(self):
		original = self.transition(10, "create")[0]
		before = scripted.load_state(self.config, record_key(self.config, self.record(10)))
		broken = self.record(20)
		broken["accounts"][1]["account"] = "Missing account for rollback test"
		plan = scripted.plan_record(self.config, broken)
		with self.assertRaises(frappe.LinkValidationError):
			scripted.apply_plan(self.config, plan)
		self.assertFalse(frappe.db.exists("Journal Entry", {"reversal_of": original}))
		self.assertEqual(scripted.load_state(self.config, record_key(self.config, self.record(10))), before)
