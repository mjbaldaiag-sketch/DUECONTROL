import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import app


class ContractLinkAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.previous_db = app.DB
        self.db_path = Path(tempfile.mktemp(prefix="duecontrol_link_analysis_", suffix=".db"))
        app.DB = self.db_path
        app.init_db()
        conn = app.db()
        conn.execute(
            "INSERT INTO empresas (razao_social, cnpj, apelido, prioridade) VALUES (?,?,?,?)",
            ("Empresa Principal", "11222333000181", "Principal", 1),
        )
        conn.execute(
            "INSERT INTO empresas (razao_social, cnpj, apelido, prioridade) VALUES (?,?,?,?)",
            ("Empresa Secundaria", "44555666000182", "Secundaria", 2),
        )
        conn.execute("INSERT INTO clientes (nome, pais) VALUES (?,?)", ("Cliente Um", "BR"))
        conn.execute("INSERT INTO clientes (nome, pais) VALUES (?,?)", ("Cliente Dois", "US"))
        conn.execute("INSERT INTO contrapartes (nome) VALUES (?)", ("Banco Principal",))
        conn.execute(
            "INSERT INTO competencias (empresa_id, descricao, data_inicial, data_final) VALUES (?,?,?,?)",
            (1, "Competência Setembro", "2026-09-01", "2026-09-30"),
        )
        self.competencia_id = conn.execute(
            "SELECT id FROM competencias WHERE descricao=?", ("Competência Setembro",)
        ).fetchone()[0]
        self.client_one = conn.execute(
            "SELECT id FROM clientes WHERE nome=?", ("Cliente Um",)
        ).fetchone()[0]
        self.client_two = conn.execute(
            "SELECT id FROM clientes WHERE nome=?", ("Cliente Dois",)
        ).fetchone()[0]
        self.bank_id = conn.execute(
            "SELECT id FROM contrapartes WHERE nome=?", ("Banco Principal",)
        ).fetchone()[0]
        self.due_main = self._due(
            conn, "DUE-MAIN", "11222333000181", self.client_one, "Cliente Um", "USD", 100
        )
        self.due_consumed = self._due(
            conn, "DUE-CONSUMED", "11222333000181", self.client_one, "Cliente Um", "USD", 40
        )
        self.due_eur = self._due(
            conn, "DUE-EUR", "11222333000181", self.client_one, "Cliente Um", "EUR", 30
        )
        self.due_secondary = self._due(
            conn, "DUE-SECONDARY", "44555666000182", self.client_one, "Cliente Um", "USD", 70
        )
        self.due_other_client = self._due(
            conn, "DUE-OTHER-CLIENT", "11222333000181", self.client_two, "Cliente Dois", "USD", 500
        )
        self.due_not_averbated = self._due(
            conn, "DUE-NOT-AVERBATED", "11222333000181", self.client_one, "Cliente Um", "USD", 900,
            status_averbacao=app.STATUS_AVERBACAO_NAO,
        )
        self.contract_main = self._contract(
            conn, "C-MAIN", "11222333000181", self.client_one, "Cliente Um", "USD", 200,
            banco_id=self.bank_id,
        )
        self.contract_consumed = self._contract(
            conn, "C-CONSUMED", "11222333000181", self.client_one, "Cliente Um", "USD", 80,
            banco_id=self.bank_id,
        )
        self.contract_eur = self._contract(
            conn, "C-EUR", "11222333000181", self.client_one, "Cliente Um", "EUR", 50,
            banco_id=self.bank_id,
        )
        self.contract_financial = self._contract(
            conn, "C-FINANCIAL", "11222333000181", self.client_one, "Cliente Um", "USD", 100,
            category=app.CATEGORIA_CAMBIO_FINANCEIRO,
            banco_id=self.bank_id,
        )
        self.contract_manual_zero = self._contract(
            conn, "C-MANUAL-ZERO", "11222333000181", self.client_one, "Cliente Um", "USD", 120,
            saldo_zerado_manual=1,
            banco_id=self.bank_id,
        )
        self.contract_ppe_only = self._contract(
            conn, "C-PPE-ONLY", "11222333000181", self.client_one, "Cliente Um", "USD", 100,
            banco_id=self.bank_id,
        )
        self.contract_due_and_ppe = self._contract(
            conn, "C-DUE-AND-PPE", "11222333000181", self.client_one, "Cliente Um", "USD", 100,
            banco_id=self.bank_id,
        )

        operation_id = conn.execute(
            """
            INSERT INTO operacoes_financeiras
                (cliente_id, empresa_id, moeda, categoria_operacao,
                 valor_contratado_moeda, valor_contratado_brl)
            VALUES (?,?,?,?,?,?)
            """,
            (self.client_one, 1, "USD", "PPE", 100, 0),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO operacoes_financeiras_contratos
                (operacao_financeira_id, contrato_id, moeda, valor_vinculado)
            VALUES (?,?,?,?)
            """,
            (operation_id, self.contract_ppe_only, "USD", 100),
        )
        mixed_operation_id = conn.execute(
            """
            INSERT INTO operacoes_financeiras
                (cliente_id, empresa_id, moeda, categoria_operacao,
                 valor_contratado_moeda, valor_contratado_brl)
            VALUES (?,?,?,?,?,?)
            """,
            (self.client_one, 1, "USD", "PPE", 20, 0),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO operacoes_financeiras_contratos
                (operacao_financeira_id, contrato_id, moeda, valor_vinculado)
            VALUES (?,?,?,?)
            """,
            (mixed_operation_id, self.contract_due_and_ppe, "USD", 20),
        )

        self._movement(conn, self.due_main, None, "UTILIZACAO", 20)
        self._link(conn, self.due_main, self.contract_main, 30)
        self._link(conn, self.due_main, self.contract_due_and_ppe, 30)
        self._movement(conn, self.due_consumed, None, "UTILIZACAO", 40)
        self._link(conn, self.due_eur, self.contract_eur, 10)
        self._link(conn, self.due_not_averbated, self.contract_main, 100)
        conn.commit()
        conn.close()
        self.client = app.app.test_client()

    def tearDown(self):
        app.DB = self.previous_db
        self.db_path.unlink(missing_ok=True)

    def _due(
        self, conn, number, cnpj, client_id, client, currency, value,
        status_averbacao=app.STATUS_AVERBACAO_SIM,
    ):
        conn.execute(
            """
            INSERT INTO dues
                (numero_due, cnpj, cliente, cliente_id, moeda, valor_original,
                 status, status_averbacao)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                number, cnpj, client, client_id, currency, value,
                app.STATUS_PENDENTE, status_averbacao,
            ),
        )
        return conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    def _contract(
        self, conn, number, cnpj, client_id, client, currency, value,
        category=app.CATEGORIA_CAMBIO_EXPORTACAO, saldo_zerado_manual=0,
        banco_id=None,
    ):
        conn.execute(
            """
            INSERT INTO contratos
                (numero_contrato, banco_id, banco_liquidacao_id, banco, banco_credito,
                 banco_liquidacao, cnpj, cliente, cliente_id,
                 moeda, valor_moeda, status, categoria_cambio, saldo_zerado_manual)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                number, banco_id, banco_id,
                "Banco Principal", "Banco Principal", "Banco Principal",
                cnpj, client, client_id, currency, value, app.STATUS_PENDENTE,
                category, saldo_zerado_manual,
            ),
        )
        return conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    def _movement(self, conn, due_id, contract_id, kind, value):
        conn.execute(
            """
            INSERT INTO due_movimentacoes
                (due_id, contrato_id, data_movimentacao, tipo, valor)
            VALUES (?,?,?,?,?)
            """,
            (due_id, contract_id, "2026-09-01", kind, value),
        )

    def _link(self, conn, due_id, contract_id, value):
        conn.execute(
            "INSERT INTO due_contratos (due_id, contrato_id, valor_vinculado) VALUES (?,?,?)",
            (due_id, contract_id, value),
        )
        link_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            """
            INSERT INTO due_movimentacoes
                (due_id, contrato_id, due_contrato_id, data_movimentacao, tipo, valor)
            VALUES (?,?,?,?,?,?)
            """,
            (due_id, contract_id, link_id, "2026-09-01", "VINCULACAO", value),
        )

    def _context(
        self, party_type="cliente", party_id=None, empresa_id=None,
        competencia_data_inicial=None, competencia_data_final=None,
    ):
        party_id = party_id or self.client_one
        party_key = f"{party_type}:{party_id}"
        label = "Cliente — Cliente Um" if party_type == "cliente" else "Contraparte — Banco Principal"
        return {
            "empresa_id": empresa_id,
            "competencia_key": None,
            "competencia": None,
            "party_key": party_key,
            "party_type": party_type,
            "party_id": party_id,
            "competencia_data_inicial": competencia_data_inicial,
            "competencia_data_final": competencia_data_final,
            "partes": [{"key": party_key, "tipo": party_type, "id": party_id, "label": label}],
        }

    def _data(self, context=None):
        conn = app.db()
        try:
            with app.app.test_request_context("/contratos/analise-vinculos"):
                app.g.global_context = context or self._context()
                return app._montar_analise_vinculos(conn)
        finally:
            conn.close()

    def test_consolidates_full_totals_and_open_balances_by_company_and_currency(self):
        data = self._data()
        rows = {(row["empresa"], row["moeda"]): row for row in data["linhas"]}

        main = rows[("Principal", "USD")]
        self.assertEqual(main["total_due"], Decimal("140"))
        self.assertEqual(main["total_contrato"], Decimal("480"))
        self.assertEqual(main["total_due_vinculado"], Decimal("60"))
        self.assertEqual(main["saldo_due"], Decimal("20"))
        self.assertEqual(main["saldo_contrato"], Decimal("420"))

        secondary = rows[("Secundaria", "USD")]
        self.assertEqual(secondary["total_due"], Decimal("70"))
        self.assertEqual(secondary["total_contrato"], Decimal("0"))
        self.assertEqual(secondary["saldo_due"], Decimal("70"))
        self.assertEqual(len(data["totais_gerais"]), 2)
        self.assertNotIn("C-FINANCIAL", str(rows))

    def test_not_averbated_due_is_excluded_from_every_indicator(self):
        data = self._data()
        main = next(row for row in data["linhas"] if row["empresa"] == "Principal" and row["moeda"] == "USD")
        self.assertEqual(main["total_due"], Decimal("140"))
        self.assertEqual(main["total_due_vinculado"], Decimal("60"))
        self.assertEqual(main["saldo_due"], Decimal("20"))
        self.assertEqual(main["saldo_contrato"], Decimal("420"))

    def test_ppe_only_contract_keeps_full_balance_and_financing_link(self):
        conn = app.db()
        try:
            summary = app.contract_summary(conn, self.contract_ppe_only)
        finally:
            conn.close()

        self.assertEqual(summary["vinculado"], Decimal("100"))
        self.assertEqual(summary["saldo"], Decimal("100"))

    def test_due_and_ppe_contract_reduces_balance_only_by_due(self):
        conn = app.db()
        try:
            summary = app.contract_summary(conn, self.contract_due_and_ppe)
        finally:
            conn.close()

        self.assertEqual(summary["vinculado"], Decimal("50"))
        self.assertEqual(summary["saldo"], Decimal("70"))

    def test_counterparty_context_filters_due_and_contracts_through_existing_relations(self):
        data = self._data(self._context("contraparte", self.bank_id))
        rows = {(row["empresa"], row["moeda"]): row for row in data["linhas"]}
        self.assertIn(("Principal", "USD"), rows)
        self.assertIn(("Principal", "EUR"), rows)
        self.assertNotIn(("Secundaria", "USD"), rows)

    def test_company_context_hides_grand_total(self):
        data = self._data(self._context(empresa_id=1))
        self.assertTrue(all(row["empresa"] == "Principal" for row in data["linhas"]))
        self.assertEqual(data["totais_gerais"], [])

    def test_competence_context_filters_due_and_contract_records(self):
        conn = app.db()
        conn.execute(
            "UPDATE dues SET competencia_id=? WHERE id=?",
            (self.competencia_id, self.due_main),
        )
        conn.execute(
            "UPDATE contratos SET competencia_id=? WHERE id=?",
            (self.competencia_id, self.contract_main),
        )
        conn.commit()
        conn.close()

        data = self._data(self._context(
            competencia_data_inicial="2026-09-01",
            competencia_data_final="2026-09-30",
        ))
        rows = {(row["empresa"], row["moeda"]): row for row in data["linhas"]}
        self.assertEqual(set(rows), {("Principal", "USD")})
        self.assertEqual(rows[("Principal", "USD")]["total_due"], Decimal("100"))
        self.assertEqual(rows[("Principal", "USD")]["total_contrato"], Decimal("300"))

    def test_route_requires_party_and_is_read_only(self):
        conn = app.db()
        before = conn.execute("SELECT COUNT(*) FROM due_contratos").fetchone()[0]
        conn.close()

        response = self.client.get("/contratos/analise-vinculos")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Selecione um Cliente/Contraparte", html)
        self.assertIn("An&aacute;lise de V&iacute;nculos", html)

        with self.client.session_transaction() as session:
            session[app.GLOBAL_CONTEXT_PARTY_KEY] = f"cliente:{self.client_one}"
        response = self.client.get("/contratos/analise-vinculos")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("TOTAL DU-Es VINCULADAS", html)
        self.assertIn("SALDO DISPON", html)
        self.assertIn("TOTAL GERAL", html)
        self.assertIn("window.print()", html)
        self.assertIn("sort=total_due", html)

        self.assertEqual(self.client.post("/contratos/analise-vinculos").status_code, 405)
        conn = app.db()
        after = conn.execute("SELECT COUNT(*) FROM due_contratos").fetchone()[0]
        conn.close()
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
