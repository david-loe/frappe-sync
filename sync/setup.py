# Copyright (c) 2026, david-loe and contributors

import frappe

from sync.sync.constants import SYNC_RUN, SYNC_RUN_ITEM

DEFAULT_PARTNER_TYPES = (
	{
		"partner_type_code": "mssql",
		"label": "MSSQL",
		"default_port": 1433,
		"db_api_module": "pyodbc",
		"supports_table": 1,
		"supports_query": 1,
		"description": "Microsoft SQL Server connector.",
	},
	{
		"partner_type_code": "postgres",
		"label": "Postgres",
		"default_port": 5432,
		"db_api_module": "psycopg",
		"supports_table": 1,
		"supports_query": 1,
		"description": "PostgreSQL connector.",
	},
	{
		"partner_type_code": "firebird",
		"label": "Firebird",
		"default_port": 3050,
		"db_api_module": "fdb",
		"supports_table": 1,
		"supports_query": 1,
		"description": "Firebird SQL connector.",
	},
)

SYNC_RUN_ITEM_INDEXES = (
	("sync_run_creation_index", ("sync_run", "creation")),
	("status_creation_index", ("status", "creation")),
	("sync_run_status_creation_index", ("sync_run", "status", "creation")),
)
SYNC_RUN_RETENTION_INDEXES = (
	("status_finished_at_index", ("status", "finished_at")),
	("status_creation_index", ("status", "creation")),
)


def after_migrate():
	ensure_default_partner_types()
	ensure_default_sync_settings()
	ensure_sync_run_item_indexes()
	ensure_sync_run_retention_indexes()
	ensure_scripted_processing_indexes()


def before_tests():
	ensure_default_partner_types()
	ensure_default_sync_settings()
	ensure_sync_run_item_indexes()
	ensure_sync_run_retention_indexes()
	ensure_scripted_processing_indexes()


def ensure_index(doctype, fields, index_name):
	"""Reuse indexes with the same leading columns, regardless of their name."""
	if frappe.db.db_type == "mariadb":
		indexes = {}
		for row in frappe.db.sql(
			"SELECT INDEX_NAME, COLUMN_NAME, SUB_PART FROM information_schema.STATISTICS "
			"WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_TYPE = 'BTREE' "
			"ORDER BY INDEX_NAME, SEQ_IN_INDEX",
			("tab" + doctype,),
			as_dict=True,
		):
			indexes.setdefault(row.INDEX_NAME, []).append(row.COLUMN_NAME if row.SUB_PART is None else None)
		if any(columns[: len(fields)] == list(fields) for columns in indexes.values()):
			return
	frappe.db.add_index(doctype, fields, index_name=index_name)


def ensure_scripted_processing_indexes():
	if frappe.db.table_exists("Journal Entry") and frappe.get_meta("Journal Entry").has_field("reversal_of"):
		ensure_index("Journal Entry", ("reversal_of", "docstatus"), "sync_reversal_status_index")

	if frappe.db.db_type == "mariadb" and frappe.db.table_exists("Sync Record State"):
		ensure_state_prefix_index()


def ensure_state_prefix_index():
	"""Index existing serialized keys without rewriting state or blocking writers."""
	table = "tabSync Record State"
	if frappe.db.has_index(table, "sync_key_scope_idx"):
		return
	try:
		frappe.db.commit()
		if not frappe.db.has_column("Sync Record State", "sync_key_prefix"):
			frappe.db.sql(
				"ALTER TABLE `tabSync Record State` ADD COLUMN sync_key_prefix VARCHAR(7) "
				"AS (LEFT(record_key,7)) VIRTUAL, ALGORITHM=INSTANT, LOCK=NONE"
			)
		frappe.db.sql(
			"ALTER TABLE `tabSync Record State` ADD INDEX sync_key_scope_idx "
			"(sync_definition,sync_key_prefix,name), ALGORITHM=NOCOPY, LOCK=NONE"
		)
	except Exception as exc:
		# MariaDB reports unsupported online ALTER algorithms/locking with these
		# error codes. Leave the existing LIKE scan available on such engines.
		if not exc.args or exc.args[0] not in (1845, 1846, 1847):
			raise
		frappe.logger("sync").warning("Online state prefix index unavailable: %s", exc)


def ensure_sync_run_retention_indexes():
	if not frappe.db.table_exists(SYNC_RUN):
		return
	for index_name, fields in SYNC_RUN_RETENTION_INDEXES:
		frappe.db.add_index(SYNC_RUN, fields, index_name=index_name)


def ensure_sync_run_item_indexes():
	if not frappe.db.table_exists(SYNC_RUN_ITEM):
		return

	for index_name, fields in SYNC_RUN_ITEM_INDEXES:
		frappe.db.add_index(SYNC_RUN_ITEM, fields, index_name=index_name)


def ensure_default_partner_types():
	for payload in DEFAULT_PARTNER_TYPES:
		if frappe.db.exists("Sync Partner Type", payload["partner_type_code"]):
			doc = frappe.get_doc("Sync Partner Type", payload["partner_type_code"])
			doc.update(payload)
			doc.save(ignore_permissions=True)
			continue

		doc = frappe.new_doc("Sync Partner Type")
		doc.update(payload)
		doc.insert(ignore_permissions=True)


def ensure_default_sync_settings():
	exists = getattr(getattr(frappe, "db", None), "exists", None)
	if callable(exists):
		try:
			if not exists("DocType", "Sync Settings"):
				return
		except Exception:
			pass
	payload = {
		"stale_run_timeout_minutes": 180,
		"run_retention_days_success": 90,
		"run_retention_days_error": 365,
	}
	try:
		doc = frappe.get_single("Sync Settings")
	except Exception:
		doc = frappe.new_doc("Sync Settings")
	doc.update({fieldname: getattr(doc, fieldname, None) or value for fieldname, value in payload.items()})
	doc.save(ignore_permissions=True)
