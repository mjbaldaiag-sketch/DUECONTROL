import io
import tempfile
import unittest
from pathlib import Path

import pandas as pd

import app


class DueNumberTests(unittest.TestCase):
    def setUp(self):
        self.previous_db = app.DB
        self.db_path = Path(tempfile.mktemp(prefix="duecontrol_due_number_test_", suffix=".db"))
        app.DB = self.db_path
        app.init_db()
        conn = app.db()
        conn.execute(
            "INSERT INTO empresas (razao_social, cnpj, apelido) VALUES (?,?,?)",
            ("Empresa Teste", "45765914000181", "Teste"),
        )
        conn.execute(
            "INSERT INTO competencias (empresa_id, descricao, data_inicial, data_final) "
            "VALUES (?,?,?,?)",
            (1, "Setembro/2026", "2026-09-01", "2026-09-30"),
        )
        conn.execute("INSERT INTO clientes (nome, pais) VALUES (?,?)", ("Cliente Teste", "BR"))
        conn.commit()
        conn.close()
        self.client = app.app.test_client()

    def tearDown(self):
        app.DB = self.previous_db
        self.db_path.unlink(missing_ok=True)

    def _due_form(self, numero):
        return {
            "numero_due": numero,
            "chave_acesso": "12345678901234",
            "empresa_id": "1",
            "cliente_id": "1",
            "competencia_id": "1",
            "moeda": "USD",
            "valor_original": "100,00",
            "status_averbacao": "SIM",
            "observacao": "",
        }

    def _insert_due(self, numero, value=100):
        conn = app.db()
        sequence = conn.execute("SELECT COUNT(*) FROM dues").fetchone()[0] + 1
        conn.execute(
            """
            INSERT INTO dues
                (numero_due, chave_acesso, cnpj, cliente, cliente_id, moeda,
                 valor_original, status, status_averbacao)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                numero,
                f"{sequence:014d}",
                "45765914000181",
                "Cliente Teste",
                1,
                "USD",
                value,
                "PENDENTE",
                "SIM",
            ),
        )
        due_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        conn.close()
        return due_id

    def test_normalizes_complete_numbers_and_allows_partial_filters(self):
        self.assertEqual(
            app.normalize_numero_due("26br0009519589"),
            "26BR000951958-9",
        )
        self.assertEqual(
            app.normalize_numero_due("26BR000951958--9"),
            "26BR000951958-9",
        )
        self.assertEqual(
            app.normalize_numero_due("26BR0009", allow_partial=True),
            "26BR0009",
        )

    def test_rejects_invalid_due_numbers(self):
        invalid_values = (None, "", "26BR000951958", "26BR00095195890", "26BR000951958@9")
        for value in invalid_values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                app.normalize_numero_due(value)

    def test_new_due_is_persisted_in_canonical_format(self):
        response = self.client.post("/due/nova", data=self._due_form("26br0009519589"))

        self.assertEqual(response.status_code, 302)
        conn = app.db()
        row = conn.execute(
            "SELECT numero_due, created_at, data_due, status_averbacao FROM dues"
        ).fetchone()
        conn.close()
        self.assertEqual(row["numero_due"], "26BR000951958-9")
        self.assertRegex(row["created_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(row["data_due"], row["created_at"][:10])
        self.assertEqual(row["status_averbacao"], "SIM")

    def test_status_averbacao_is_required_and_rejects_other_values(self):
        for value in (None, "TALVEZ"):
            data = self._due_form("26BR0009519589")
            if value is None:
                data.pop("status_averbacao")
            else:
                data["status_averbacao"] = value
            with self.subTest(value=value):
                response = self.client.post("/due/nova", data=data)
                self.assertEqual(response.status_code, 200)
                self.assertIn("STATUS AVERBAÇÃO", response.get_data(as_text=True))
                conn = app.db()
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM dues").fetchone()[0], 0)
                conn.close()

    def test_status_averbacao_can_be_changed_on_edit(self):
        self.client.post("/due/nova", data=self._due_form("26BR0009519589"))
        conn = app.db()
        due_id = conn.execute("SELECT id FROM dues").fetchone()[0]
        conn.close()

        data = self._due_form("26BR0009519590")
        data["status_averbacao"] = "NÃO"
        response = self.client.post(f"/due/{due_id}/editar", data=data)

        self.assertEqual(response.status_code, 302)
        conn = app.db()
        self.assertEqual(
            conn.execute(
                "SELECT status_averbacao FROM dues WHERE id=?", (due_id,)
            ).fetchone()[0],
            "NÃO",
        )
        conn.close()

    def test_status_averbacao_is_visible_in_due_views_and_card(self):
        data = self._due_form("26BR0009519589")
        data["status_averbacao"] = "NÃO"
        self.client.post("/due/nova", data=data)
        conn = app.db()
        due_id = conn.execute("SELECT id FROM dues").fetchone()[0]
        conn.close()

        detail = self.client.get(f"/due/{due_id}").get_data(as_text=True)
        self.assertIn("STATUS AVERBAÇÃO", detail)
        self.assertIn("due-averbacao-card--nao", detail)
        self.assertIn("status-averbacao--nao", detail)
        css = Path("static/style.css").read_text(encoding="utf-8")
        self.assertIn(".status-averbacao--sim .status-averbacao__dot{background:#2f9e54}", css)
        self.assertIn(".status-averbacao--nao .status-averbacao__dot{background:#c92a2a}", css)

        report = self.client.get(f"/due/{due_id}/relatorio").get_data(as_text=True)
        self.assertIn("STATUS AVERBAÇÃO", report)
        listing = self.client.get("/dues").get_data(as_text=True)
        self.assertIn("STATUS AVERBAÇÃO", listing)
        dashboard = self.client.get("/").get_data(as_text=True)
        self.assertIn("STATUS AVERBAÇÃO", dashboard)

    def test_new_due_form_does_not_show_receipt_date(self):
        response = self.client.get("/due/nova")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertNotIn("Data de recebimento", html)
        self.assertIn('name="competencia_id"', html)

    def test_invalid_new_due_is_not_persisted(self):
        response = self.client.post("/due/nova", data=self._due_form("26BR000951958@9"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("número da DU-E", response.get_data(as_text=True))
        conn = app.db()
        count = conn.execute("SELECT COUNT(*) FROM dues").fetchone()[0]
        conn.close()
        self.assertEqual(count, 0)

    def test_edit_due_is_persisted_in_canonical_format(self):
        self.client.post("/due/nova", data=self._due_form("26BR0009519589"))
        conn = app.db()
        original = conn.execute("SELECT id, created_at, data_due FROM dues").fetchone()
        conn.close()

        response = self.client.post(
            f"/due/{original['id']}/editar",
            data=self._due_form("26br0009519590"),
        )

        self.assertEqual(response.status_code, 302)
        conn = app.db()
        row = conn.execute(
            "SELECT numero_due, created_at, data_due FROM dues WHERE id=?",
            (original["id"],),
        ).fetchone()
        conn.close()
        self.assertEqual(row["numero_due"], "26BR000951959-0")
        self.assertEqual(row["created_at"], original["created_at"])
        self.assertEqual(row["data_due"], original["data_due"])

    def test_edit_preserves_legacy_receipt_date_and_launch_timestamp(self):
        conn = app.db()
        conn.execute(
            """INSERT INTO dues
               (numero_due, chave_acesso, cnpj, cliente, cliente_id, moeda,
                valor_original, status, created_at, data_due, competencia_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "26BR000951958-9", "12345678901234", "45765914000181",
                "Cliente Teste", 1, "USD", 100, "PENDENTE",
                "2026-08-20 09:30:00", "2026-08-15", 1,
            ),
        )
        due_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        conn.close()

        response = self.client.post(
            f"/due/{due_id}/editar",
            data=self._due_form("26BR0009519590"),
        )

        self.assertEqual(response.status_code, 302)
        conn = app.db()
        row = conn.execute(
            "SELECT created_at, data_due FROM dues WHERE id=?", (due_id,)
        ).fetchone()
        conn.close()
        self.assertEqual(row["created_at"], "2026-08-20 09:30:00")
        self.assertEqual(row["data_due"], "2026-08-15")

    def test_edit_form_allows_deleting_due_without_relationships(self):
        due_id = self._insert_due("DUE-DELETE-FREE")

        response = self.client.get(f"/due/{due_id}/editar")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn(f'action="/due/{due_id}/excluir"', html)
        self.assertIn("Excluir DUE", html)
        self.assertNotIn("disabled title=\"Remova os relacionamentos", html)

        response = self.client.post(f"/due/{due_id}/excluir")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/dues", response.location)
        conn = app.db()
        self.assertIsNone(
            conn.execute("SELECT id FROM dues WHERE id=?", (due_id,)).fetchone()
        )
        conn.close()

    def test_due_deletion_is_blocked_by_each_relationship_type(self):
        relationship_names = ("movement", "contract", "invoice", "financing")
        for relationship in relationship_names:
            with self.subTest(relationship=relationship):
                due_id = self._insert_due(f"DUE-BLOCK-{relationship.upper()}")
                conn = app.db()
                if relationship == "movement":
                    conn.execute(
                        """
                        INSERT INTO due_movimentacoes
                            (due_id, data_movimentacao, tipo, valor)
                        VALUES (?,?,?,?)
                        """,
                        (due_id, "2026-09-01", "UTILIZACAO", 10),
                    )
                elif relationship == "contract":
                    conn.execute(
                        "INSERT INTO contratos (numero_contrato, moeda, valor_moeda) VALUES (?,?,?)",
                        (f"CONTRACT-{due_id}", "USD", 100),
                    )
                    contract_id = conn.execute(
                        "SELECT last_insert_rowid()"
                    ).fetchone()[0]
                    conn.execute(
                        "INSERT INTO due_contratos (due_id, contrato_id, valor_vinculado) VALUES (?,?,?)",
                        (due_id, contract_id, 10),
                    )
                elif relationship == "invoice":
                    conn.execute(
                        """
                        INSERT INTO invoices
                            (empresa_id, numero_invoice, tipo_documento, moeda, valor_moeda)
                        VALUES (?,?,?,?,?)
                        """,
                        (1, f"INVOICE-{due_id}", "COMMERCIAL_INVOICE", "USD", 100),
                    )
                    invoice_id = conn.execute(
                        "SELECT last_insert_rowid()"
                    ).fetchone()[0]
                    conn.execute(
                        "INSERT INTO due_invoice (due_id, invoice_id, valor_vinculado) VALUES (?,?,?)",
                        (due_id, invoice_id, 10),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO operacoes_financeiras
                            (numero_operacao, empresa_id, moeda, categoria_operacao,
                             valor_contratado_moeda, valor_contratado_brl)
                        VALUES (?,?,?,?,?,?)
                        """,
                        (f"OPERATION-{due_id}", 1, "USD", "ACC", 100, 0),
                    )
                    operation_id = conn.execute(
                        "SELECT last_insert_rowid()"
                    ).fetchone()[0]
                    conn.execute(
                        """
                        INSERT INTO operacoes_financeiras_dues
                            (operacao_financeira_id, due_id, moeda, valor_vinculado)
                        VALUES (?,?,?,?)
                        """,
                        (operation_id, due_id, "USD", 10),
                    )
                conn.commit()
                conn.close()

                response = self.client.post(
                    f"/due/{due_id}/excluir", follow_redirects=True
                )

                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                self.assertIn("Exclusao bloqueada", html)
                conn = app.db()
                self.assertIsNotNone(
                    conn.execute("SELECT id FROM dues WHERE id=?", (due_id,)).fetchone()
                )
                conn.close()

    def test_due_edit_shows_blocking_reasons_and_disabled_delete_button(self):
        due_id = self._insert_due("DUE-EDIT-BLOCKED")
        conn = app.db()
        conn.execute(
            "INSERT INTO due_movimentacoes (due_id, data_movimentacao, tipo, valor) VALUES (?,?,?,?)",
            (due_id, "2026-09-01", "UTILIZACAO", 10),
        )
        conn.commit()
        conn.close()

        response = self.client.get(f"/due/{due_id}/editar")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("disabled title=\"Remova os relacionamentos", html)
        self.assertIn("movimentacao", html)
        self.assertNotIn(f'action="/due/{due_id}/excluir"', html)

    def test_due_delete_returns_not_found_for_unknown_due(self):
        response = self.client.post("/due/999999/excluir")

        self.assertEqual(response.status_code, 404)

    def test_due_batch_deletes_only_free_dues_and_preserves_blocked_links(self):
        free_id = self._insert_due("DUE-BATCH-FREE")
        blocked_id = self._insert_due("DUE-BATCH-BLOCKED")
        conn = app.db()
        conn.execute(
            "INSERT INTO due_movimentacoes (due_id, data_movimentacao, tipo, valor) VALUES (?,?,?,?)",
            (blocked_id, "2026-09-01", "UTILIZACAO", 10),
        )
        conn.commit()
        conn.close()

        listing = self.client.get("/dues").get_data(as_text=True)
        self.assertIn("Somente DUEs sem relacionamentos", listing)

        response = self.client.post(
            "/dues/excluir-lote",
            data={"selected_ids": [str(free_id), str(blocked_id)]},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("DUE-BATCH-BLOCKED", html)
        self.assertIn("movimentacao", html)
        conn = app.db()
        self.assertIsNone(conn.execute("SELECT id FROM dues WHERE id=?", (free_id,)).fetchone())
        self.assertIsNotNone(conn.execute("SELECT id FROM dues WHERE id=?", (blocked_id,)).fetchone())
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM due_movimentacoes WHERE due_id=?",
                (blocked_id,),
            ).fetchone()[0],
            1,
        )
        conn.close()

    def test_due_batch_rejects_invalid_selection_without_partial_delete(self):
        due_id = self._insert_due("DUE-BATCH-STALE")

        response = self.client.post(
            "/dues/excluir-lote",
            data={"selected_ids": [str(due_id), "999999"]},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        conn = app.db()
        self.assertIsNotNone(
            conn.execute("SELECT id FROM dues WHERE id=?", (due_id,)).fetchone()
        )
        conn.close()

    def test_filter_matches_unformatted_and_partial_values(self):
        conn = app.db()
        conn.execute(
            "INSERT INTO dues (numero_due, moeda, valor_original) VALUES (?,?,?)",
            ("26BR000951958-9", "USD", 100),
        )
        conn.commit()
        conn.close()

        for query in ("26BR0009519589", "26BR000951958-9", "26BR0009"):
            with self.subTest(query=query):
                response = self.client.get("/dues", query_string={"numero_due": query})
                self.assertEqual(response.status_code, 200)
                self.assertIn("26BR000951958-9", response.get_data(as_text=True))

    def test_invalid_filter_does_not_return_all_dues(self):
        conn = app.db()
        conn.execute(
            "INSERT INTO dues (numero_due, moeda, valor_original) VALUES (?,?,?)",
            ("26BR000951958-9", "USD", 100),
        )
        conn.commit()
        conn.close()

        response = self.client.get("/dues", query_string={"numero_due": "26BR000951958@9"})

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Nenhuma DU-E encontrada", html)
        self.assertNotIn("26BR000951958-9", html)

    def test_status_averbacao_filter_is_shared_with_excel_export(self):
        conn = app.db()
        conn.executemany(
            "INSERT INTO dues (numero_due, moeda, valor_original, status_averbacao) VALUES (?,?,?,?)",
            [
                ("DUE-SIM", "USD", 100, "SIM"),
                ("DUE-NAO", "USD", 100, "NÃO"),
            ],
        )
        conn.commit()
        conn.close()

        response = self.client.get("/dues", query_string={"status_averbacao": "NÃO"})
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("DUE-NAO", html)
        self.assertNotIn("DUE-SIM", html)

        export = self.client.get(
            "/dues/exportar", query_string={"status_averbacao": "NÃO"}
        )
        self.assertEqual(export.status_code, 200)
        exported = pd.read_excel(io.BytesIO(export.data), sheet_name="DU-Es")
        self.assertIn("STATUS AVERBAÇÃO", exported.columns)
        self.assertEqual(exported["Número da DU-E"].tolist(), ["DUE-NAO"])

    def test_due_model_requires_and_documents_status_averbacao(self):
        response = self.client.get("/dues/modelo")
        self.assertEqual(response.status_code, 200)
        workbook = pd.ExcelFile(io.BytesIO(response.data))
        model = pd.read_excel(io.BytesIO(response.data), sheet_name="DU-Es")
        orientations = pd.read_excel(io.BytesIO(response.data), sheet_name="Orientações")
        self.assertIn("status_averbacao", model.columns)
        self.assertIn("STATUS_AVERBACAO", orientations.columns)
        self.assertEqual(
            set(orientations["STATUS_AVERBACAO"].dropna()), {"SIM", "NÃO"}
        )
        self.assertIn("DU-Es", workbook.sheet_names)

    def test_excel_import_requires_valid_status_averbacao(self):
        def upload(row):
            workbook = io.BytesIO()
            pd.DataFrame([row]).to_excel(workbook, index=False)
            workbook.seek(0)
            return self.client.post(
                "/dues/importar",
                data={"arquivo": (workbook, "due-status.xlsx")},
                content_type="multipart/form-data",
            )

        missing = upload({
            "numero_due": "26BR0011495403",
            "chave_acesso": "62345678901234",
            "cnpj": "45.765.914/0001-81",
            "valor_original": 100,
        })
        self.assertEqual(missing.status_code, 302)

        invalid = upload({
            "numero_due": "26BR0011495414",
            "chave_acesso": "72345678901234",
            "cnpj": "45.765.914/0001-81",
            "valor_original": 100,
            "status_averbacao": "TALVEZ",
        })
        self.assertEqual(invalid.status_code, 200)
        conn = app.db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM dues").fetchone()[0], 0)
        conn.close()

    def test_excel_import_normalizes_and_rejects_invalid_or_duplicate_numbers(self):
        frame = pd.DataFrame([
            {
                "numero_due": "26br0009519589",
                "chave_acesso": "12345678901234",
                "cnpj": "45.765.914/0001-81",
                "valor_original": 100,
                "status_averbacao": "SIM",
            },
            {
                "numero_due": "26BR000951958-9",
                "chave_acesso": "22345678901234",
                "cnpj": "45.765.914/0001-81",
                "valor_original": 100,
                "status_averbacao": "SIM",
            },
            {
                "numero_due": "26BR000951958@0",
                "chave_acesso": "32345678901234",
                "cnpj": "45.765.914/0001-81",
                "valor_original": 100,
                "status_averbacao": "NÃO",
            },
        ])
        workbook = io.BytesIO()
        frame.to_excel(workbook, index=False)
        workbook.seek(0)

        response = self.client.post(
            "/dues/importar",
            data={"arquivo": (workbook, "dues.xlsx")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("26BR000951958-9", html)
        conn = app.db()
        rows = conn.execute("SELECT numero_due, created_at, data_due FROM dues").fetchall()
        conn.close()
        self.assertEqual([row[0] for row in rows], ["26BR000951958-9"])
        self.assertEqual(rows[0][2], rows[0][1][:10])

    def test_excel_import_normalizes_registered_client_name_and_links_id(self):
        conn = app.db()
        conn.execute(
            "INSERT INTO clientes (nome, pais) VALUES (?,?)",
            ("ETG COMMODITIES B. V.", "NL"),
        )
        conn.commit()
        client_id = conn.execute(
            "SELECT id FROM clientes WHERE nome=?", ("ETG COMMODITIES B. V.",)
        ).fetchone()[0]
        conn.close()

        frame = pd.DataFrame([{
            "numero_due": "26BR0011495381",
            "chave_acesso": "42345678901234",
            "cnpj": "45.765.914/0001-81",
            "cliente": "  ETG   COMMODITIES  ",
            "valor_original": 100,
            "status_averbacao": "NÃO",
        }])
        workbook = io.BytesIO()
        frame.to_excel(workbook, index=False)
        workbook.seek(0)

        response = self.client.post(
            "/dues/importar",
            data={"arquivo": (workbook, "due-client.xlsx")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("Clientes normalizados", response.get_data(as_text=True))
        conn = app.db()
        due = conn.execute(
            "SELECT cliente, cliente_id FROM dues WHERE numero_due=?",
            ("26BR001149538-1",),
        ).fetchone()
        conn.close()
        self.assertEqual(tuple(due), ("ETG COMMODITIES B. V.", client_id))

    def test_excel_import_assigns_current_open_competence_by_company(self):
        frame = pd.DataFrame([{
            "numero_due": "26BR0011495392",
            "chave_acesso": "52345678901234",
            "cnpj": "45.765.914/0001-81",
            "valor_original": 100,
            "status_averbacao": "SIM",
        }])
        workbook = io.BytesIO()
        frame.to_excel(workbook, index=False)
        workbook.seek(0)

        response = self.client.post(
            "/dues/importar",
            data={"arquivo": (workbook, "due-competence.xlsx")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200)
        conn = app.db()
        due = conn.execute(
            "SELECT competencia_id FROM dues WHERE numero_due=?",
            ("26BR001149539-2",),
        ).fetchone()
        conn.close()
        self.assertEqual(due["competencia_id"], 1)

    def test_init_migrates_legacy_due_client_name_to_registered_client(self):
        conn = app.db()
        conn.execute(
            "INSERT INTO clientes (nome, pais) VALUES (?,?)",
            ("LOUIS DREYFUS COMPANY SUISSE SA", "CH"),
        )
        conn.execute(
            "INSERT INTO dues (numero_due, cliente, moeda, valor_original) VALUES (?,?,?,?)",
            ("26BR001148381-2", "LOUIS DREYFUS COMPANY SUISSE", "USD", 100),
        )
        conn.commit()
        client_id = conn.execute(
            "SELECT id FROM clientes WHERE nome=?",
            ("LOUIS DREYFUS COMPANY SUISSE SA",),
        ).fetchone()[0]
        conn.close()

        app.init_db()

        conn = app.db()
        due = conn.execute(
            "SELECT cliente, cliente_id FROM dues WHERE numero_due=?",
            ("26BR001148381-2",),
        ).fetchone()
        conn.close()
        self.assertEqual(tuple(due), ("LOUIS DREYFUS COMPANY SUISSE SA", client_id))

    def test_init_migrates_legacy_dues_to_sim_status_averbacao(self):
        previous_db = app.DB
        legacy_path = Path(tempfile.mktemp(prefix="duecontrol_legacy_status_", suffix=".db"))
        try:
            app.DB = legacy_path
            conn = app.db()
            conn.execute("""
                CREATE TABLE dues (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    numero_due TEXT NOT NULL UNIQUE,
                    data_due TEXT,
                    cnpj TEXT,
                    cliente TEXT,
                    cliente_id INTEGER,
                    moeda TEXT NOT NULL DEFAULT 'USD',
                    valor_original REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PENDENTE',
                    observacao TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    competencia_id INTEGER
                )
            """)
            conn.executemany(
                "INSERT INTO dues (numero_due, moeda, valor_original) VALUES (?,?,?)",
                [("LEGACY-DUE-1", "USD", 10), ("LEGACY-DUE-2", "USD", 20)],
            )
            conn.commit()
            conn.close()

            app.init_db()

            conn = app.db()
            rows = conn.execute(
                "SELECT status_averbacao FROM dues ORDER BY id"
            ).fetchall()
            conn.close()
            self.assertEqual([row[0] for row in rows], ["SIM", "SIM"])
        finally:
            app.DB = previous_db
            legacy_path.unlink(missing_ok=True)

    def test_init_migrates_missing_due_competence_by_company_and_operation_date(self):
        conn = app.db()
        conn.execute(
            "INSERT INTO dues (numero_due, cnpj, moeda, valor_original, data_due) VALUES (?,?,?,?,?)",
            ("26BR001149539-2", "45.765.914/0001-81", "USD", 100, "2026-09-22"),
        )
        conn.commit()
        conn.close()

        app.init_db()

        conn = app.db()
        due = conn.execute(
            "SELECT competencia_id FROM dues WHERE numero_due=?",
            ("26BR001149539-2",),
        ).fetchone()
        conn.close()
        self.assertEqual(due["competencia_id"], 1)

    def test_global_excel_export_includes_company_alias(self):
        conn = app.db()
        conn.execute(
            "INSERT INTO dues (numero_due, cnpj, moeda, valor_original) VALUES (?,?,?,?)",
            ("26BR000951958-9", "45765914000181", "USD", 100),
        )
        conn.commit()
        conn.close()

        response = self.client.get("/dues/exportar")

        self.assertEqual(response.status_code, 200)
        exported = pd.read_excel(io.BytesIO(response.data), sheet_name="DU-Es")
        self.assertIn("Apelido Empresa", exported.columns)
        self.assertEqual(exported.iloc[0]["Apelido Empresa"], "Teste")


if __name__ == "__main__":
    unittest.main()
