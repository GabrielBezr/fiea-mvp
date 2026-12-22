"""Testes das rotas do servidor que separam salas de mesmo nome em unidades diferentes."""

import csv
import importlib.util
import io
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inventario import esquema  # noqa: E402

TEM_FLASK = importlib.util.find_spec("flask") is not None
if TEM_FLASK:
    from inventario import servidor  # noqa: E402


@unittest.skipUnless(TEM_FLASK, "Flask não instalado (use o .venv do servidor)")
class TestSalasPorUnidade(unittest.TestCase):
    def setUp(self):
        # O servidor abre conexões que não fecha; no Windows o arquivo fica preso até o fim.
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self._db_original = servidor.CAMINHO_DB
        servidor.CAMINHO_DB = Path(self._temp.name) / "teste.db"
        self.addCleanup(setattr, servidor, "CAMINHO_DB", self._db_original)

        con = esquema.conectar(servidor.CAMINHO_DB)
        self.addCleanup(con.close)
        for unidade, nome in (("UFAL", "Almoxarifado"), ("SENAI", "Almoxarifado"), ("UFAL", "Lab A")):
            con.execute("INSERT INTO sala (unidade, nome) VALUES (?, ?)", (unidade, nome))
        self.salas = {
            (linha["unidade"], linha["nome"]): linha["id"]
            for linha in con.execute("SELECT id, unidade, nome FROM sala")
        }
        for patrimonio, unidade in (("1", "UFAL"), ("2", "SENAI")):
            con.execute(
                "INSERT INTO bem (patrimonio, descricao, sala_esperada_id, importado_em) "
                "VALUES (?, ?, ?, '2026-10-21')",
                (patrimonio, "Bem " + patrimonio, self.salas[(unidade, "Almoxarifado")]),
            )
        con.commit()
        self.con = con
        self.cliente = servidor.app.test_client()

    def _patrimonios(self, url):
        resposta = self.cliente.get(url)
        self.assertEqual(resposta.status_code, 200)
        return sorted(b["patrimonio"] for b in resposta.get_json())

    def test_bens_da_sala_ficam_na_unidade_pedida(self):
        self.assertEqual(self._patrimonios("/api/bens?sala=Almoxarifado&unidade=UFAL"), ["1"])
        self.assertEqual(self._patrimonios("/api/bens?sala=almoxarifado&unidade=SENAI"), ["2"])

    def test_sem_unidade_ou_com_unidade_desconhecida_filtra_so_pelo_nome(self):
        # Comportamento anterior, mantido para coletor com unidade desconhecida digitada à mão.
        # Já 'Ufal' corresponde a 'UFAL' (case-insensitive) e filtra apenas a unidade UFAL.
        self.assertEqual(self._patrimonios("/api/bens?sala=Almoxarifado"), ["1", "2"])
        self.assertEqual(self._patrimonios("/api/bens?sala=Almoxarifado&unidade=Ufal"), ["1"])
        self.assertEqual(self._patrimonios("/api/bens?sala=Almoxarifado&unidade=Desconhecida"), ["1", "2"])

    def test_cadastro_de_bem_usa_o_id_da_sala(self):
        sala_senai = self.salas[("SENAI", "Almoxarifado")]
        resposta = self.cliente.post("/cadastrar", data={
            "patrimonio": "3", "descricao": "Mesa", "sala": str(sala_senai),
        })
        self.assertEqual(resposta.status_code, 302)
        linha = self.con.execute("SELECT sala_esperada_id FROM bem WHERE patrimonio = '3'").fetchone()
        self.assertEqual(linha["sala_esperada_id"], sala_senai)

    def test_cadastro_ainda_aceita_o_nome_da_sala(self):
        resposta = self.cliente.post("/cadastrar", data={
            "patrimonio": "4", "descricao": "Cadeira", "sala": "Lab A",
        })
        self.assertEqual(resposta.status_code, 302)
        linha = self.con.execute("SELECT sala_esperada_id FROM bem WHERE patrimonio = '4'").fetchone()
        self.assertEqual(linha["sala_esperada_id"], self.salas[("UFAL", "Lab A")])


@unittest.skipUnless(TEM_FLASK, "Flask não instalado (use o .venv do servidor)")
class TestSincronizacao(unittest.TestCase):
    """/api/sincronizar: o que o coletor manda pelo Wi-Fi tem de chegar inteiro."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self._db_original = servidor.CAMINHO_DB
        servidor.CAMINHO_DB = Path(self._temp.name) / "teste.db"
        self.addCleanup(setattr, servidor, "CAMINHO_DB", self._db_original)

        self.con = esquema.conectar(servidor.CAMINHO_DB)
        self.addCleanup(self.con.close)
        self.con.execute("INSERT INTO sala (unidade, nome) VALUES ('UFAL', 'Lab A')")
        self.con.commit()
        self.cliente = servidor.app.test_client()

    def _enviar(self, leituras, pendencias=None):
        # Mesmo formato do SyncManager.sincronizarVarredura: um evento por leitura.
        resposta = self.cliente.post("/api/sincronizar", json={
            "sessao": {"id": "S1", "unidade": "UFAL", "operador": "Ana"},
            "varredura": {"id": "S1-v01", "sala": "Lab A", "tecnica": "movel_ambiente",
                          "potencia_dbm": 25, "inicio": "2026-10-26 10:00:00.000",
                          "fim": "2026-10-26 10:02:00.000", "duracao_s": 120},
            "leituras": leituras,
            "pendencias": pendencias or [],
        })
        self.assertEqual(resposta.status_code, 200)

    @staticmethod
    def _evento(epc, rssi, instante):
        return {"epc": epc, "rssi": rssi, "metodo": "RFID",
                "primeira_leitura": instante, "ultima_leitura": instante}

    def _linhas(self):
        return {
            (r["epc"], r["metodo"]): dict(r)
            for r in self.con.execute("SELECT * FROM leitura WHERE varredura_id = 'S1-v01'")
        }

    def test_eventos_da_mesma_etiqueta_viram_uma_linha_com_contagem_e_rssi(self):
        self._enviar([
            self._evento("aaa", 60, "2026-10-26 10:00:01.000"),
            self._evento("AAA", 80, "2026-10-26 10:00:03.000"),
            self._evento("AAA", 70, "2026-10-26 10:00:02.000"),
            self._evento("BBB", 50, "2026-10-26 10:00:04.000"),
        ])
        linhas = self._linhas()

        self.assertEqual(set(linhas), {("AAA", "RFID"), ("BBB", "RFID")})
        aaa = linhas[("AAA", "RFID")]
        self.assertEqual(aaa["leituras"], 3)
        self.assertEqual((aaa["rssi_min"], aaa["rssi_medio"], aaa["rssi_max"]), (60, 70.0, 80))
        self.assertEqual(aaa["primeira_leitura"], "2026-10-26 10:00:01.000")
        self.assertEqual(aaa["ultima_leitura"], "2026-10-26 10:00:03.000")
        self.assertEqual(linhas[("BBB", "RFID")]["leituras"], 1)

    def test_leituras_ja_agregadas_continuam_aceitas(self):
        self._enviar([{"epc": "AAA", "metodo": "RFID", "leituras": 10, "rssi_min": 60,
                       "rssi_medio": 65.0, "rssi_max": 70,
                       "primeira_leitura": "2026-10-26 10:00:01.000",
                       "ultima_leitura": "2026-10-26 10:00:09.000"}])
        aaa = self._linhas()[("AAA", "RFID")]

        self.assertEqual((aaa["leituras"], aaa["rssi_min"], aaa["rssi_medio"], aaa["rssi_max"]),
                         (10, 60, 65.0, 70))

    def test_reenviar_a_mesma_varredura_nao_duplica(self):
        eventos = [self._evento("AAA", 60, "2026-10-26 10:00:01.000"),
                   self._evento("AAA", 80, "2026-10-26 10:00:02.000")]
        self._enviar(eventos)
        self._enviar(eventos)

        self.assertEqual(self._linhas()[("AAA", "RFID")]["leituras"], 2)

    def test_envio_antigo_sem_resolucoes_nao_apaga_as_ja_recebidas(self):
        # A fila offline pode entregar o envio do fim da varredura depois do que levou
        # as resoluções de Pendências.
        eventos = [self._evento("AAA", 60, "2026-10-26 10:00:01.000")]
        self._enviar(eventos, [{"patrimonio": "7", "epc": "BBB", "metodo": "MANUAL",
                                "timestamp": "2026-10-26 10:05:00.000"}])
        self._enviar(eventos)

        self.assertEqual(set(self._linhas()), {("AAA", "RFID"), ("BBB", "MANUAL")})

    def test_lista_nova_de_resolucoes_substitui_a_anterior(self):
        eventos = [self._evento("AAA", 60, "2026-10-26 10:00:01.000")]
        self._enviar(eventos, [{"patrimonio": "7", "epc": "BBB", "metodo": "MANUAL"}])
        self._enviar(eventos, [{"patrimonio": "8", "epc": "CCC", "metodo": "FALTANTE"}])

        self.assertEqual(set(self._linhas()), {("AAA", "RFID"), ("CCC", "FALTANTE")})

    def test_sessao_com_fim_zerado_grava_como_nulo_e_nao_1969(self):
        resposta = self.cliente.post("/api/sincronizar", json={
            "sessao": {
                "id": "S_ABERTA", "unidade": "UFAL", "operador": "Rafael",
                "inicio": "2026-10-26 10:00:00", "fim": "1969-12-31 21:00:00",
                "duracao_s": -29889749, "n_varreduras": 1
            },
            "varredura": {
                "id": "S_ABERTA-v01", "sala": "Lab A", "tecnica": "movel_ambiente",
                "inicio": "2026-10-26 10:00:00", "fim": "2026-10-26 10:05:00",
                "duracao_s": 300
            },
            "leituras": [],
        })
        self.assertEqual(resposta.status_code, 200)
        s = self.con.execute("SELECT * FROM sessao WHERE id = 'S_ABERTA'").fetchone()
        self.assertIsNone(s["fim"])
        self.assertIsNone(s["duracao_s"])

    def test_sincronizacao_apenas_sessao_encerra_com_sucesso(self):
        # 1. Cria a sessão em andamento
        self.cliente.post("/api/sincronizar", json={
            "sessao": {"id": "S_ENC", "unidade": "UFAL", "operador": "Rafael", "inicio": "2026-10-26 10:00:00"},
            "varredura": {"id": "S_ENC-v01", "sala": "Lab A", "tecnica": "movel_ambiente",
                          "inicio": "2026-10-26 10:00:00", "fim": "2026-10-26 10:05:00", "duracao_s": 300},
            "leituras": [],
        })
        # 2. Envia encerramento apenas com sessao (sem varredura)
        resposta = self.cliente.post("/api/sincronizar", json={
            "sessao": {
                "id": "S_ENC", "unidade": "UFAL", "operador": "Rafael",
                "inicio": "2026-10-26 10:00:00", "fim": "2026-10-26 10:30:00",
                "duracao_s": 1800, "n_varreduras": 1
            }
        })
        self.assertEqual(resposta.status_code, 200)
        s = self.con.execute("SELECT * FROM sessao WHERE id = 'S_ENC'").fetchone()
        self.assertEqual(s["fim"], "2026-10-26 10:30:00")
        self.assertEqual(s["duracao_s"], 1800)

    def test_endpoint_encerrar_sessao_calcula_duracao_se_ausente(self):
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio) VALUES ('S_AUTO', 'UFAL', 'Rafael', '2026-10-26 10:00:00')"
        )
        self.con.commit()
        resposta = self.cliente.post("/api/encerrar_sessao", json={
            "id": "S_AUTO",
            "fim": "2026-10-26 10:15:00",
        })
        self.assertEqual(resposta.status_code, 200)
        s = self.con.execute("SELECT * FROM sessao WHERE id = 'S_AUTO'").fetchone()
        self.assertEqual(s["fim"], "2026-10-26 10:15:00")
        self.assertEqual(s["duracao_s"], 900)

    def test_formatar_data_hora_retorna_em_aberto_para_ano_1969_ou_1970(self):
        self.assertEqual(servidor.formatar_data_hora(None), "Em aberto")
        self.assertEqual(servidor.formatar_data_hora(""), "Em aberto")
        self.assertEqual(servidor.formatar_data_hora("1969-12-31 21:00:00"), "Em aberto")
        self.assertEqual(servidor.formatar_data_hora("1970-01-01 00:00:00"), "Em aberto")
        self.assertEqual(servidor.formatar_data_hora("2026-10-26 10:00:00"), "26/10/2026 10:00")

    def test_formatar_duracao_horas_minutos_segundos(self):
        self.assertEqual(servidor.formatar_duracao(None), "")
        self.assertEqual(servidor.formatar_duracao(0), "0s")
        self.assertEqual(servidor.formatar_duracao(45), "45s")
        self.assertEqual(servidor.formatar_duracao(120), "2min")
        self.assertEqual(servidor.formatar_duracao(125), "2min 5s")
        self.assertEqual(servidor.formatar_duracao(3600), "1h")
        self.assertEqual(servidor.formatar_duracao(3665), "1h 1min 5s")
        self.assertEqual(servidor.formatar_duracao(7230), "2h 30s")

    def test_encerrar_sessao_reseta_encerrada_auto(self):
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio, encerrada_auto) VALUES ('S_ENC_AUTO', 'UFAL', 'Rafael', '2026-10-26 10:00:00', 1)"
        )
        self.con.commit()
        resposta = self.cliente.post("/api/encerrar_sessao", json={
            "id": "S_ENC_AUTO",
            "fim": "2026-10-26 10:30:00",
            "duracao_s": 1800,
        })
        self.assertEqual(resposta.status_code, 200)
        s = self.con.execute("SELECT * FROM sessao WHERE id = 'S_ENC_AUTO'").fetchone()
        self.assertEqual(s["encerrada_auto"], 0)
        self.assertEqual(s["fim"], "2026-10-26 10:30:00")

    def test_sincronizar_com_fim_reseta_encerrada_auto(self):
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio, encerrada_auto) VALUES ('S_SYNC_AUTO', 'UFAL', 'Rafael', '2026-10-26 10:00:00', 1)"
        )
        self.con.commit()
        resposta = self.cliente.post("/api/sincronizar", json={
            "sessao": {
                "id": "S_SYNC_AUTO", "unidade": "UFAL", "operador": "Rafael",
                "inicio": "2026-10-26 10:00:00", "fim": "2026-10-26 10:30:00",
                "duracao_s": 1800, "n_varreduras": 1
            }
        })
        self.assertEqual(resposta.status_code, 200)
        s = self.con.execute("SELECT * FROM sessao WHERE id = 'S_SYNC_AUTO'").fetchone()
        self.assertEqual(s["encerrada_auto"], 0)
        self.assertEqual(s["fim"], "2026-10-26 10:30:00")

    def test_fechamento_automatico_virada_dia_2359(self):
        # 1. Sessão de data anterior sem varreduras deve fechar às 23:59:59
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio) VALUES ('S_PASSADA_SEM_VAR', 'UFAL', 'Rafael', '2026-10-01 10:00:00')"
        )
        # 2. Sessão de data anterior com varredura concluída deve fechar com o fim da varredura
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio) VALUES ('S_PASSADA_COM_VAR', 'UFAL', 'Rafael', '2026-10-01 10:00:00')"
        )
        self.con.execute(
            "INSERT INTO varredura (id, sessao_id, numero, inicio, fim, tecnica, potencia_dbm, arquivo_origem, importado_em, linhas_brutas) "
            "VALUES ('S_PASSADA_COM_VAR-v01', 'S_PASSADA_COM_VAR', 1, '2026-10-01 10:05:00', '2026-10-01 10:20:00', 'movel', 25, 'teste.csv', '2026-10-01', 0)"
        )
        self.con.commit()

        # Re-conecta para acionar a verificação de inicialização do esquema
        con_reaberta = esquema.conectar(servidor.CAMINHO_DB)
        self.addCleanup(con_reaberta.close)

        s_sem_var = con_reaberta.execute("SELECT * FROM sessao WHERE id = 'S_PASSADA_SEM_VAR'").fetchone()
        self.assertEqual(s_sem_var["encerrada_auto"], 1)
        self.assertEqual(s_sem_var["fim"], "2026-10-01 23:59:59")
        self.assertGreater(s_sem_var["duracao_s"], 0)

        s_com_var = con_reaberta.execute("SELECT * FROM sessao WHERE id = 'S_PASSADA_COM_VAR'").fetchone()
        self.assertEqual(s_com_var["encerrada_auto"], 1)
        self.assertEqual(s_com_var["fim"], "2026-10-01 10:20:00")
        self.assertEqual(s_com_var["duracao_s"], 20 * 60)

    def test_sala_desconhecida_recusa_sync_sem_gravar_nada(self):
        resposta = self.cliente.post("/api/sincronizar", json={
            "sessao": {"id": "S2", "unidade": "UFAL", "operador": "Ana"},
            "varredura": {"id": "S2-v01", "sala": "Sala Inexistente",
                          "tecnica": "movel_ambiente", "potencia_dbm": 25,
                          "inicio": "2026-10-26 10:00:00.000",
                          "fim": "2026-10-26 10:02:00.000", "duracao_s": 120},
            "leituras": [self._evento("AAA", 60, "2026-10-26 10:00:01.000")],
            "pendencias": [],
        })
        self.assertEqual(resposta.status_code, 409)
        corpo = resposta.get_json()
        self.assertEqual(corpo["status"], "sala_desconhecida")
        self.assertEqual(corpo["sala"], "Sala Inexistente")
        self.assertEqual(corpo["unidade"], "UFAL")
        self.assertIn("Lab A", corpo["salas"])
        self.assertIsNone(self.con.execute("SELECT id FROM sessao WHERE id = 'S2'").fetchone())
        self.assertIsNone(self.con.execute("SELECT id FROM sala WHERE nome = 'Sala Inexistente'").fetchone())

    def test_sala_com_caso_diferente_e_aceita(self):
        resposta = self.cliente.post("/api/sincronizar", json={
            "sessao": {"id": "S3", "unidade": "UFAL", "operador": "Ana"},
            "varredura": {"id": "S3-v01", "sala": "lab a",
                          "tecnica": "movel_ambiente", "potencia_dbm": 25,
                          "inicio": "2026-10-26 10:00:00.000",
                          "fim": "2026-10-26 10:02:00.000", "duracao_s": 120},
            "leituras": [self._evento("AAA", 60, "2026-10-26 10:00:01.000")],
            "pendencias": [],
        })

        self.assertEqual(resposta.status_code, 200)


@unittest.skipUnless(TEM_FLASK, "Flask não instalado (use o .venv do servidor)")
class TestApiSalas(unittest.TestCase):
    """POST /api/salas: o coletor cria a sala pré-apontando-a quando ela falta."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self._db_original = servidor.CAMINHO_DB
        servidor.CAMINHO_DB = Path(self._temp.name) / "teste.db"
        self.addCleanup(setattr, servidor, "CAMINHO_DB", self._db_original)

        self.con = esquema.conectar(servidor.CAMINHO_DB)
        self.addCleanup(self.con.close)
        self.con.execute("INSERT INTO sala (unidade, nome) VALUES ('UFAL', 'Lab A')")
        self.con.commit()
        self.cliente = servidor.app.test_client()

    def test_criar_sala_e_idempotente(self):
        r1 = self.cliente.post("/api/salas", json={"nome": "Almoxarifado", "unidade": "UFAL"})
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r1.get_json()["status"], "sucesso")

        r2 = self.cliente.post("/api/salas", json={"nome": "almoxarifado", "unidade": "UFAL"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["status"], "ja_existia")

        total = self.con.execute("SELECT COUNT(*) AS c FROM sala WHERE nome LIKE '%lmoxarifado%'").fetchone()["c"]
        self.assertEqual(total, 1)

    def test_sem_nome_recusa_criacao(self):
        resposta = self.cliente.post("/api/salas", json={"unidade": "UFAL"})
        self.assertEqual(resposta.status_code, 400)


@unittest.skipUnless(TEM_FLASK, "Flask não instalado (use o .venv do servidor)")
class TestRelatorioSalaProvavel(unittest.TestCase):
    """Relatório e CSV mostram a sala provável do bem lido em duas salas vizinhas."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self._db_original = servidor.CAMINHO_DB
        servidor.CAMINHO_DB = Path(self._temp.name) / "teste.db"
        self.addCleanup(setattr, servidor, "CAMINHO_DB", self._db_original)

        con = esquema.conectar(servidor.CAMINHO_DB)
        self.addCleanup(con.close)
        for nome in ("Lab A", "Lab B", "Lab C"):
            con.execute("INSERT INTO sala (unidade, nome) VALUES ('UFAL', ?)", (nome,))
        salas = {r["nome"]: r["id"] for r in con.execute("SELECT id, nome FROM sala")}
        for patrimonio, sala, epc in (("1", "Lab A", "AAA"), ("2", "Lab C", "CCC"),
                                      ("3", "Lab A", "DDD")):
            con.execute(
                "INSERT INTO bem (patrimonio, descricao, sala_esperada_id, epc, importado_em) "
                "VALUES (?, ?, ?, ?, '2026-10-26')",
                (patrimonio, "Bem " + patrimonio, salas[sala], epc),
            )
        con.commit()
        self.cliente = servidor.app.test_client()

        # Lab A e Lab B varridos do mesmo jeito; o Lab C fica sem varredura.
        # AAA: mais forte no A (sala dele). CCC: parecido nos dois, e o Lab C nao foi
        # varrido. DDD: mais forte no B. EEE: sem cadastro, mais forte no A.
        sinais = {"Lab A": {"AAA": 82, "CCC": 61, "DDD": 60, "EEE": 80},
                  "Lab B": {"AAA": 71, "CCC": 63, "DDD": 80, "EEE": 60}}
        for numero, (sala, por_epc) in enumerate(sinais.items(), start=1):
            leituras = [
                {"epc": epc, "rssi": rssi, "metodo": "RFID",
                 "primeira_leitura": f"2026-10-26 10:0{numero}:0{i}.000",
                 "ultima_leitura": f"2026-10-26 10:0{numero}:0{i}.000"}
                for epc, rssi in por_epc.items() for i in range(2)
            ]
            resposta = self.cliente.post("/api/sincronizar", json={
                "sessao": {"id": "S4", "unidade": "UFAL", "operador": "Ana"},
                "varredura": {"id": f"S4-v0{numero}", "sala": sala, "tecnica": "movel_ambiente",
                              "potencia_dbm": 25, "inicio": "2026-10-26 10:00:00.000"},
                "leituras": leituras,
            })
            self.assertEqual(resposta.status_code, 200)

    def test_relatorio_mostra_sala_indeterminada_e_sala_provavel(self):
        resposta = self.cliente.get("/relatorio?sessao=S4")
        self.assertEqual(resposta.status_code, 200)
        html = resposta.get_data(as_text=True)

        self.assertIn("Sala Indeterminada (1)", html)
        self.assertIn('data-situacao="indeterminado"', html)
        self.assertIn("Varra a sala Lab C para decidir", html)
        self.assertIn("Provável: <strong>Lab B</strong>", html)
        self.assertIn("Transferência provável para Lab B", html)

    def test_csv_traz_a_sala_provavel_nas_ultimas_colunas(self):
        resposta = self.cliente.get("/relatorio/S4/exportar-csv")
        self.assertEqual(resposta.status_code, 200)
        linhas = list(csv.reader(io.StringIO(resposta.data.decode("utf-8-sig")), delimiter=";"))
        cabecalho, dados = linhas[0], {linha[0] if linha[0] != "N/A" else linha[2]: linha
                                       for linha in linhas[1:]}

        # As colunas antigas continuam no mesmo lugar.
        self.assertEqual(cabecalho[:9], ["Patrimonio", "Descricao", "EPC", "Sala_Esperada",
                                         "Salas_Lidas", "Situacao", "Unidade", "Sessao_ID",
                                         "Diagnostico"])
        self.assertEqual(cabecalho[9:], ["Sala_Provavel", "Criterio", "Sinal_Por_Sala", "Metodo"])
        self.assertEqual(dados["1"][5], "LOCALIZADO")
        self.assertEqual(dados["1"][9:], ["Lab A", "Sinal mais forte", "Lab A: 82; Lab B: 71", "RFID"])
        self.assertEqual(dados["2"][5], "INDETERMINADO")
        self.assertEqual(dados["2"][9:11], ["", "Sala esperada não varrida"])
        self.assertEqual(dados["3"][5], "FORA DO LOCAL")
        self.assertEqual(dados["3"][9:11], ["Lab B", "Sinal mais forte"])
        self.assertEqual(dados["EEE"][9:11], ["Lab A", "Sinal mais forte"])


@unittest.skipUnless(TEM_FLASK, "Flask não instalado (use o .venv do servidor)")
class TestExclusaoSala(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self._db_original = servidor.CAMINHO_DB
        servidor.CAMINHO_DB = Path(self._temp.name) / "teste.db"
        self.addCleanup(setattr, servidor, "CAMINHO_DB", self._db_original)

        self.con = esquema.conectar(servidor.CAMINHO_DB)
        self.addCleanup(self.con.close)
        self.cliente = servidor.app.test_client()

        # Cria salas
        self.con.execute("INSERT INTO sala (unidade, nome) VALUES ('UFAL', 'Sala Vazia')")
        self.con.execute("INSERT INTO sala (unidade, nome) VALUES ('UFAL', 'Sala Com Bens')")
        self.con.execute("INSERT INTO sala (unidade, nome) VALUES ('UFAL', 'Sala Com Varreduras')")

        salas = {r["nome"]: r["id"] for r in self.con.execute("SELECT id, nome FROM sala")}
        self.id_vazia = salas["Sala Vazia"]
        self.id_com_bens = salas["Sala Com Bens"]
        self.id_com_varreduras = salas["Sala Com Varreduras"]

        # Bem vinculado
        self.con.execute(
            "INSERT INTO bem (patrimonio, descricao, sala_esperada_id, importado_em) "
            "VALUES ('B1', 'Item 1', ?, '2026-10-27')",
            (self.id_com_bens,),
        )

        # Sessão e Varredura vinculada
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio) VALUES ('S_TESTE', 'UFAL', 'Op', '2026-10-27')"
        )
        self.con.execute(
            "INSERT INTO varredura (id, sessao_id, numero, sala_id, inicio, arquivo_origem, importado_em, linhas_brutas) "
            "VALUES ('S_TESTE-v01', 'S_TESTE', 1, ?, '2026-10-27', 'teste.csv', '2026-10-27', 0)",
            (self.id_com_varreduras,),
        )
        self.con.commit()

    def test_excluir_sala_vazia_tem_sucesso(self):
        resposta = self.cliente.post(f"/salas/excluir/{self.id_vazia}", follow_redirects=True)
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("excluída com sucesso", resposta.get_data(as_text=True))
        linha = self.con.execute("SELECT id FROM sala WHERE id = ?", (self.id_vazia,)).fetchone()
        self.assertIsNone(linha)

    def test_excluir_sala_com_bens_e_bloqueado(self):
        resposta = self.cliente.post(f"/salas/excluir/{self.id_com_bens}", follow_redirects=True)
        self.assertEqual(resposta.status_code, 200)
        texto = resposta.get_data(as_text=True)
        self.assertIn("Não é possível excluir", texto)
        self.assertIn("bem vinculado", texto)
        linha = self.con.execute("SELECT id FROM sala WHERE id = ?", (self.id_com_bens,)).fetchone()
        self.assertIsNotNone(linha)

    def test_excluir_sala_com_varredura_e_bloqueado_sem_erro_500(self):
        resposta = self.cliente.post(f"/salas/excluir/{self.id_com_varreduras}", follow_redirects=True)
        self.assertEqual(resposta.status_code, 200)
        texto = resposta.get_data(as_text=True)
        self.assertIn("Não é possível excluir", texto)
        self.assertIn("varredura registrada", texto)
        linha = self.con.execute("SELECT id FROM sala WHERE id = ?", (self.id_com_varreduras,)).fetchone()
        self.assertIsNotNone(linha)

    def test_excluir_sala_inexistente(self):
        resposta = self.cliente.post("/salas/excluir/99999", follow_redirects=True)
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("Sala não encontrada", resposta.get_data(as_text=True))

    def test_listagem_mostra_contagem_de_varreduras(self):
        resposta = self.cliente.get("/salas")
        self.assertEqual(resposta.status_code, 200)
        texto = resposta.get_data(as_text=True)
        self.assertIn("1 varredura", texto)


@unittest.skipUnless(TEM_FLASK, "Flask não instalado (use o .venv do servidor)")
class TestAssociacaoTagEBens(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self._db_original = servidor.CAMINHO_DB
        servidor.CAMINHO_DB = Path(self._temp.name) / "teste.db"
        self.addCleanup(setattr, servidor, "CAMINHO_DB", self._db_original)

        con = esquema.conectar(servidor.CAMINHO_DB)
        self.addCleanup(con.close)
        con.execute("INSERT INTO sala (unidade, nome) VALUES ('SENAI', 'Almoxarifado')")
        self.sala_id = con.execute("SELECT id FROM sala").fetchone()["id"]
        con.execute(
            "INSERT INTO bem (patrimonio, descricao, sala_esperada_id, epc, metalico, importado_em) "
            "VALUES ('101', 'Monitor Dell', ?, 'E28011111111', 0, '2026-10-28')",
            (self.sala_id,)
        )
        con.commit()
        self.con = con
        self.cliente = servidor.app.test_client()

    def test_cadastro_bem_com_tag_duplicada_avisa_conflito(self):
        # Tenta cadastrar bem '102' com a mesma tag do bem '101'
        resposta = self.cliente.post("/cadastrar", data={
            "patrimonio": "102", "descricao": "Teclado", "sala": str(self.sala_id),
            "epc": "E28011111111"
        }, follow_redirects=True)
        self.assertEqual(resposta.status_code, 200)
        html = resposta.get_data(as_text=True)
        self.assertIn("já está vinculada ao bem 101", html)
        self.assertIn("Transferir Tag para este Bem", html)

        # O bem 101 ainda tem a tag
        b101 = self.con.execute("SELECT epc FROM bem WHERE patrimonio = '101'").fetchone()
        self.assertEqual(b101["epc"], "E28011111111")
        # O bem 102 não foi criado com essa tag
        b102 = self.con.execute("SELECT epc FROM bem WHERE patrimonio = '102'").fetchone()
        self.assertIsNone(b102)

    def test_transferencia_de_tag_entre_bens_com_confirmacao(self):
        # Transfere a tag do bem '101' para o bem '102' sem marcar metalico
        resposta = self.cliente.post("/cadastrar", data={
            "patrimonio": "102", "descricao": "Teclado", "sala": str(self.sala_id),
            "epc": "E28011111111", "metalico": "0", "confirmar_transferencia": "1"
        }, follow_redirects=True)
        self.assertEqual(resposta.status_code, 200)
        html = resposta.get_data(as_text=True)
        self.assertIn("Tag E28011111111 transferida do bem 101", html)

        # O bem 101 ficou sem tag
        b101 = self.con.execute("SELECT epc FROM bem WHERE patrimonio = '101'").fetchone()
        self.assertIsNone(b101["epc"])
        # O bem 102 agora tem a tag e NÃO é metálico
        b102 = self.con.execute("SELECT epc, metalico FROM bem WHERE patrimonio = '102'").fetchone()
        self.assertEqual(b102["epc"], "E28011111111")
        self.assertEqual(b102["metalico"], 0)

    def test_bloqueio_patrimonio_duplicado_no_cadastro(self):
        # Tenta cadastrar um novo bem usando o patrimônio '101' já existente
        resposta = self.cliente.post("/cadastrar", data={
            "patrimonio": "101", "descricao": "Tentativa Sobrescrever",
            "sala": str(self.sala_id), "editando": "0"
        }, follow_redirects=True)
        self.assertEqual(resposta.status_code, 200)
        html = resposta.get_data(as_text=True)
        self.assertIn("já está cadastrado", html)
        self.assertIn("Cada patrimônio deve ser único", html)

        # Garante que os dados originais do bem 101 não foram sobrescritos
        b101 = self.con.execute("SELECT descricao FROM bem WHERE patrimonio = '101'").fetchone()
        self.assertEqual(b101["descricao"], "Monitor Dell")

    def test_api_verificar_patrimonio(self):
        # Patrimônio disponível
        r1 = self.cliente.get("/api/verificar-patrimonio?patrimonio=999")
        self.assertEqual(r1.get_json()["status"], "disponivel")

        # Patrimônio já em uso
        r2 = self.cliente.get("/api/verificar-patrimonio?patrimonio=101")
        dados = r2.get_json()
        self.assertEqual(dados["status"], "em_uso")
        self.assertEqual(dados["patrimonio"], "101")
        self.assertEqual(dados["descricao"], "Monitor Dell")
        self.assertEqual(dados["sala"], "Almoxarifado")

    def test_edicao_de_bem_permite_remover_epc(self):
        # Edita bem 101 com editando=1 e epc vazio: deve remover a tag
        resposta = self.cliente.post("/cadastrar", data={
            "patrimonio": "101", "descricao": "Monitor Dell Atualizado",
            "sala": str(self.sala_id), "epc": "", "editando": "1"
        }, follow_redirects=True)
        self.assertEqual(resposta.status_code, 200)
        b101 = self.con.execute("SELECT epc, descricao FROM bem WHERE patrimonio = '101'").fetchone()
        self.assertIsNone(b101["epc"])
        self.assertEqual(b101["descricao"], "Monitor Dell Atualizado")

    def test_api_verificar_epc(self):
        # Tag disponível
        r1 = self.cliente.get("/api/verificar-epc?epc=E28099999999")
        self.assertEqual(r1.get_json()["status"], "disponivel")

        # Tag em uso por outro bem
        r2 = self.cliente.get("/api/verificar-epc?epc=E28011111111&patrimonio=102")
        self.assertEqual(r2.get_json()["status"], "em_uso")
        self.assertEqual(r2.get_json()["patrimonio"], "101")
        self.assertEqual(r2.get_json()["sala"], "Almoxarifado")

        # Tag do próprio bem
        r3 = self.cliente.get("/api/verificar-epc?epc=E28011111111&patrimonio=101")
        self.assertEqual(r3.get_json()["status"], "proprio_bem")

    def test_rota_qrcode_js(self):
        # Entrega do script qrcode.min.js localmente
        resp = self.cliente.get("/js/qrcode.min.js")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("application/javascript", resp.headers.get("Content-Type", ""))
        self.assertIn("QRCode", resp.get_data(as_text=True))

    def test_cadastro_bem_sugere_impressao_etiqueta(self):
        # Cadastra bem novo e verifica que a tela sugere impressão com QR Code
        resp = self.cliente.post("/cadastrar", data={
            "patrimonio": "105", "descricao": "Cadeira Giratória",
            "sala": str(self.sala_id), "epc": "E28055555555"
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Imprimir Etiqueta / QR Code", html)
        self.assertIn("modalEtiqueta", html)
        self.assertIn("btn-abrir-etiqueta", html)


    def test_api_status_com_fila_offline_rastreia_coletor(self):
        # Health-check sem fila
        resp = self.cliente.get("/api/status")
        self.assertEqual(resp.status_code, 200)
        dados = resp.get_json()
        self.assertEqual(dados.get("status"), "online")

        # Status do coletor sem fila
        resp_coletor = self.cliente.get("/api/status-coletor")
        self.assertEqual(resp_coletor.status_code, 200)
        dados_coletor = resp_coletor.get_json()
        self.assertTrue(dados_coletor.get("conectado"))
        self.assertEqual(dados_coletor.get("fila_pendente"), 0)

        # Health-check com fila=3
        resp = self.cliente.get("/api/status?fila=3")
        self.assertEqual(resp.status_code, 200)

        # Status do coletor agora reporta fila_pendente = 3
        resp_coletor = self.cliente.get("/api/status-coletor")
        self.assertEqual(resp_coletor.status_code, 200)
        dados_coletor = resp_coletor.get_json()
        self.assertTrue(dados_coletor.get("conectado"))
        self.assertEqual(dados_coletor.get("fila_pendente"), 3)

    def test_paginas_cadastro_contem_script_persistencia_rascunho(self):
        resp_bens = self.cliente.get("/bens")
        self.assertEqual(resp_bens.status_code, 200)
        html_bens = resp_bens.get_data(as_text=True)
        self.assertIn("CHAVE_RASCUNHO_BEM", html_bens)
        self.assertIn("btnLimparFormNovoBem", html_bens)
        self.assertIn("salvarRascunhoBem", html_bens)
        self.assertIn("restaurarRascunhoBem", html_bens)

        resp_salas = self.cliente.get("/salas")
        self.assertEqual(resp_salas.status_code, 200)
        html_salas = resp_salas.get_data(as_text=True)
        self.assertIn("CHAVE_RASCUNHO_SALA", html_salas)
        self.assertIn("campoNomeSala", html_salas)
        self.assertIn("btnLimparFormNovaSala", html_salas)
        self.assertIn("salvarRascunhoSala", html_salas)
        self.assertIn("restaurarRascunhoSala", html_salas)

    def test_gerar_token_conexao_e_api_status(self):
        from inventario.servidor import gerar_token_conexao
        self.assertEqual(gerar_token_conexao("192.168.1.150"), "C0A80196")
        self.assertEqual(gerar_token_conexao("10.0.0.1"), "0A000001")
        self.assertEqual(gerar_token_conexao("invalid"), "00000000")

        resp = self.cliente.get("/api/status")
        self.assertEqual(resp.status_code, 200)
        dados = resp.get_json()
        self.assertIn("token", dados)
        self.assertTrue(len(dados["token"]) == 8 and "-" not in dados["token"])

        resp_coletor = self.cliente.get("/api/status-coletor")
        self.assertEqual(resp_coletor.status_code, 200)
        dados_coletor = resp_coletor.get_json()
        self.assertIn("token", dados_coletor)
        self.assertEqual(dados_coletor["token"], dados["token"])

    def test_paginas_contem_mascara_e_token_conexao(self):
        for rota in ["/", "/bens", "/salas", "/relatorio"]:
            resp = self.cliente.get(rota)
            self.assertEqual(resp.status_code, 200, f"Falha na rota {rota}")
            html = resp.get_data(as_text=True)
            self.assertIn("campo-token-mascaravel", html, f"campo-token-mascaravel ausente em {rota}")
            self.assertIn("btn-toggle-token", html, f"btn-toggle-token ausente em {rota}")
            self.assertIn("campo-endereco-mascaravel", html, f"campo-endereco-mascaravel ausente em {rota}")
            self.assertIn("btn-toggle-endereco", html, f"btn-toggle-endereco ausente em {rota}")
            self.assertIn("alternarMascaraToken", html, f"alternarMascaraToken ausente em {rota}")
            self.assertIn("alternarMascaraEndereco", html, f"alternarMascaraEndereco ausente em {rota}")
            self.assertIn("••••••••••", html, f"Mascara do token ausente em {rota}")
            self.assertIn("••••••••••••••••", html, f"Mascara do endereco ausente em {rota}")


@unittest.skipUnless(TEM_FLASK, "Flask não instalado (use o .venv do servidor)")
class TestIndicadoresRelatorio(unittest.TestCase):
    """RF11/RF13: cobertura RFID sobre bens esperados (P2) e indicadores de tempo e custo (P3)."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self._db_original = servidor.CAMINHO_DB
        servidor.CAMINHO_DB = Path(self._temp.name) / "teste.db"
        self.addCleanup(setattr, servidor, "CAMINHO_DB", self._db_original)

        self.con = esquema.conectar(servidor.CAMINHO_DB)
        self.addCleanup(self.con.close)
        self.con.execute("INSERT INTO sala (unidade, nome) VALUES ('UFAL', 'Lab A')")
        self.sala_id = self.con.execute("SELECT id FROM sala").fetchone()["id"]
        self.cliente = servidor.app.test_client()

    def test_formatar_moeda_e_decimal(self):
        self.assertEqual(servidor.formatar_moeda(1178.91), "R$ 1.178,91")
        self.assertEqual(servidor.formatar_moeda(58.95), "R$ 58,95")
        self.assertEqual(servidor.formatar_moeda(-12.5), "-R$ 12,50")
        self.assertEqual(servidor.formatar_moeda(None), "R$ 0,00")
        self.assertEqual(servidor.formatar_decimal(8.0, 2), "8,00")
        self.assertEqual(servidor.formatar_decimal(95.0, 1), "95,0")
        self.assertEqual(servidor.formatar_decimal(160.0, 0), "160")

    def test_relatorio_exibe_indicadores_p3_e_cobertura_p2_para_sessao_encerrada(self):
        # 10 bens esperados na sala varrida (base proporcional: 80 min = 1,33 h-h).
        # 9 lidos por RFID -> 90,0% dos esperados (meta RFID atingida).
        # Sessao de 10 min (600s) -> 87,5% de reducao vs. base manual (meta >= 80% atingida).
        for i in range(1, 11):
            self.con.execute(
                "INSERT INTO bem (patrimonio, descricao, sala_esperada_id, epc, importado_em) "
                "VALUES (?, ?, ?, ?, '2026-10-26')",
                (str(i), f"Bem {i}", self.sala_id, f"EPC_{i:02d}"),
            )
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio, fim, duracao_s) "
            "VALUES ('S_10M', 'UFAL', 'Ana', '2026-10-26 08:00:00', '2026-10-26 08:10:00', 600)"
        )
        self.con.execute(
            "INSERT INTO varredura (id, sessao_id, numero, sala_id, inicio, fim, duracao_s, "
            "arquivo_origem, importado_em, linhas_brutas) "
            "VALUES ('S_10M-v01', 'S_10M', 1, ?, '2026-10-26 08:01:00', '2026-10-26 08:04:00', "
            "180, 'x.csv', '2026-10-26', 9)",
            (self.sala_id,),
        )
        for i in range(1, 10):
            self.con.execute(
                "INSERT INTO leitura (varredura_id, epc, metodo, leituras, primeira_leitura, ultima_leitura) "
                "VALUES ('S_10M-v01', ?, 'RFID', 3, '2026-10-26 08:01:30', '2026-10-26 08:02:00')",
                (f"EPC_{i:02d}",),
            )
        self.con.commit()

        resposta = self.cliente.get("/relatorio?sessao=S_10M")
        self.assertEqual(resposta.status_code, 200)
        html = resposta.get_data(as_text=True)

        # P2: meta calculada sobre bens esperados
        self.assertIn("Meta RFID ≥ 90%: atingida", html)
        self.assertIn("90,0%", html)
        self.assertIn("9 de 10 bens esperados", html)

        # P3: tempo, homens-hora, custo estimado e reducao proporcional (sem sinal negativo duplicado)
        self.assertIn('id="cardTempoCusto"', html)
        self.assertIn("Tempo e Custo Estimado", html)
        self.assertIn("Meta de redução (≥ 80%): atingida", html)
        self.assertIn("10min", html)
        self.assertIn("0,17 h-h", html)
        self.assertIn("R$ 1,23", html)
        self.assertIn("ref. R$ 7,37/h", html)
        self.assertIn("87,5%", html)
        self.assertNotIn("-87,5%", html)
        self.assertNotIn("RF11", html)
        self.assertNotIn("RF13", html)
        self.assertNotIn("salário mínimo", html)
        self.assertNotIn("Soma das varreduras", html)

    def test_relatorio_sessao_acima_da_base_manual_e_sem_bens_cobertos(self):
        # 1) Sem bens cadastrados na unidade: exibe duracao/custo e 'Sem bens cobertos' na reducao.
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio, fim, duracao_s) "
            "VALUES ('S_VAZIA', 'UFAL', 'Ana', '2026-10-26 09:00:00', '2026-10-26 09:02:00', 120)"
        )
        self.con.execute(
            "INSERT INTO varredura (id, sessao_id, numero, sala_id, inicio, fim, duracao_s, "
            "arquivo_origem, importado_em, linhas_brutas) "
            "VALUES ('S_VAZIA-v01', 'S_VAZIA', 1, ?, '2026-10-26 09:00:00', '2026-10-26 09:02:00', "
            "120, 'x.csv', '2026-10-26', 0)",
            (self.sala_id,),
        )
        self.con.commit()

        r_vazia = self.cliente.get("/relatorio?sessao=S_VAZIA")
        self.assertEqual(r_vazia.status_code, 200)
        html_vazia = r_vazia.get_data(as_text=True)
        self.assertIn("Sem bens cobertos", html_vazia)
        self.assertNotIn("Meta de redução", html_vazia)

        # 2) 6 bens na sala (base proporcional: 48 min) feitos em 1h (60 min -> +25,0% acima da base).
        for i in range(1, 7):
            self.con.execute(
                "INSERT INTO bem (patrimonio, descricao, sala_esperada_id, epc, importado_em) "
                "VALUES (?, ?, ?, ?, '2026-10-26')",
                (f"L{i}", f"Bem L{i}", self.sala_id, f"EPC_L{i}"),
            )
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio, fim, duracao_s) "
            "VALUES ('S_LENTA', 'UFAL', 'Ana', '2026-10-26 10:00:00', '2026-10-26 11:00:00', 3600)"
        )
        self.con.execute(
            "INSERT INTO varredura (id, sessao_id, numero, sala_id, inicio, fim, duracao_s, "
            "arquivo_origem, importado_em, linhas_brutas) "
            "VALUES ('S_LENTA-v01', 'S_LENTA', 1, ?, '2026-10-26 10:00:00', '2026-10-26 11:00:00', "
            "3600, 'x.csv', '2026-10-26', 6)",
            (self.sala_id,),
        )
        self.con.commit()

        r_lenta = self.cliente.get("/relatorio?sessao=S_LENTA")
        self.assertEqual(r_lenta.status_code, 200)
        html_lenta = r_lenta.get_data(as_text=True)
        self.assertIn("Meta de redução (≥ 80%): não atingida", html_lenta)
        self.assertIn("+25,0%", html_lenta)
        self.assertIn("Acima da base manual", html_lenta)

    def test_relatorio_sessao_aberta_usa_soma_varreduras_e_p2_nao_atinge_com_faltantes(self):
        hoje = datetime.now().strftime("%Y-%m-%d")
        # 2 bens esperados; apenas 1 lido por RFID -> 50.0% dos esperados (100% dos localizados).
        for i in (1, 2):
            self.con.execute(
                "INSERT INTO bem (patrimonio, descricao, sala_esperada_id, epc, importado_em) "
                "VALUES (?, ?, ?, ?, ?)",
                (str(i), f"Bem {i}", self.sala_id, f"EPC_A{i}", hoje),
            )
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio) "
            "VALUES ('S_PARCIAL', 'UFAL', 'Ana', ?)",
            (f"{hoje} 10:00:00",),
        )
        self.con.execute(
            "INSERT INTO varredura (id, sessao_id, numero, sala_id, inicio, fim, duracao_s, "
            "arquivo_origem, importado_em, linhas_brutas) "
            "VALUES ('S_PARCIAL-v01', 'S_PARCIAL', 1, ?, ?, ?, 600, 'x.csv', ?, 1)",
            (self.sala_id, f"{hoje} 10:00:00", f"{hoje} 10:10:00", hoje),
        )
        self.con.execute(
            "INSERT INTO leitura (varredura_id, epc, metodo, leituras, primeira_leitura, ultima_leitura) "
            "VALUES ('S_PARCIAL-v01', 'EPC_A1', 'RFID', 2, ?, ?)",
            (f"{hoje} 10:01:00", f"{hoje} 10:02:00"),
        )
        self.con.commit()

        resposta = self.cliente.get("/relatorio?sessao=S_PARCIAL")
        self.assertEqual(resposta.status_code, 200)
        html = resposta.get_data(as_text=True)

        self.assertIn("Meta RFID ≥ 90%: não atingida", html)
        self.assertIn("50,0%", html)
        self.assertIn("1 de 2 bens esperados", html)
        self.assertIn("Soma das varreduras", html)
        self.assertIn("10min", html)

    def test_relatorio_sessao_sem_duracao_exibe_aviso_em_tempo_e_custo(self):
        hoje = datetime.now().strftime("%Y-%m-%d")
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio) "
            "VALUES ('S_SEM_DUR', 'UFAL', 'Ana', ?)",
            (f"{hoje} 10:00:00",),
        )
        self.con.execute(
            "INSERT INTO varredura (id, sessao_id, numero, sala_id, inicio, arquivo_origem, "
            "importado_em, linhas_brutas) "
            "VALUES ('S_SEM_DUR-v01', 'S_SEM_DUR', 1, ?, ?, 'x.csv', ?, 0)",
            (self.sala_id, f"{hoje} 10:00:00", hoje),
        )
        self.con.commit()

        resposta = self.cliente.get("/relatorio?sessao=S_SEM_DUR")
        self.assertEqual(resposta.status_code, 200)
        html = resposta.get_data(as_text=True)

        self.assertIn('id="cardTempoCusto"', html)
        self.assertIn("Sem duração registrada nesta sessão ainda", html)


@unittest.skipUnless(TEM_FLASK, "Flask não instalado (use o .venv do servidor)")
class TestP6CaseInsensitiveAlertasEtiqueta(unittest.TestCase):
    """P6 (CSV + case-insensitive sala/unidade), timer de alertas e alertas de etiqueta QR."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self._db_original = servidor.CAMINHO_DB
        servidor.CAMINHO_DB = Path(self._temp.name) / "teste.db"
        self.addCleanup(setattr, servidor, "CAMINHO_DB", self._db_original)

        self.con = esquema.conectar(servidor.CAMINHO_DB)
        self.addCleanup(self.con.close)
        self.con.execute("INSERT INTO sala (unidade, nome) VALUES ('UFAL', 'Lab A')")
        self.sala_id = self.con.execute("SELECT id FROM sala").fetchone()["id"]
        self.con.execute(
            "INSERT INTO bem (patrimonio, descricao, sala_esperada_id, epc, importado_em) "
            "VALUES ('501', 'Notebook', ?, 'E280111122223333', '2026-10-26')",
            (self.sala_id,),
        )
        self.con.commit()
        self.cliente = servidor.app.test_client()

    def test_salas_e_unidades_case_insensitive_web_e_api(self):
        # Tentar cadastrar 'lab a' em 'ufal' (web) nao duplica
        r_dup = self.cliente.post(
            "/salas/cadastrar",
            data={"nome": "lab a", "unidade": "ufal"},
            follow_redirects=True,
        )
        self.assertEqual(r_dup.status_code, 200)
        self.assertIn("já está cadastrada", r_dup.get_data(as_text=True))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM sala").fetchone()[0], 1)

        # Cadastrar nova sala 'Lab B' informando 'ufal' reutiliza a unidade canonica 'UFAL'
        r_nova = self.cliente.post(
            "/salas/cadastrar",
            data={"nome": "Lab B", "unidade": "ufal"},
            follow_redirects=True,
        )
        self.assertEqual(r_nova.status_code, 200)
        row_b = self.con.execute("SELECT unidade, nome FROM sala WHERE nome = 'Lab B'").fetchone()
        self.assertIsNotNone(row_b)
        self.assertEqual(row_b["unidade"], "UFAL")

        # API /api/salas tambem trata unidade e sala case-insensitive
        r_api_dup = self.cliente.post("/api/salas", json={"nome": "LAB B", "unidade": "Ufal"})
        self.assertEqual(r_api_dup.status_code, 200)
        self.assertEqual(r_api_dup.get_json()["status"], "ja_existia")

        r_api_nova = self.cliente.post("/api/salas", json={"nome": "Lab C", "unidade": "uFaL"})
        self.assertEqual(r_api_nova.status_code, 201)
        self.assertEqual(r_api_nova.get_json()["sala"]["unidade"], "UFAL")

        # /api/sincronizar com unidade e sala em caixa diferente aceita e grava unidade canonica
        r_sync = self.cliente.post("/api/sincronizar", json={
            "sessao": {"id": "S_CASE", "unidade": "ufal", "operador": "Ana"},
            "varredura": {"id": "S_CASE-v01", "sala": "lab a", "tecnica": "movel_ambiente",
                          "inicio": "2026-10-26 10:00:00.000", "fim": "2026-10-26 10:02:00.000", "duracao_s": 120},
            "leituras": [],
        })
        self.assertEqual(r_sync.status_code, 200)
        s = self.con.execute("SELECT unidade FROM sessao WHERE id = 'S_CASE'").fetchone()
        self.assertEqual(s["unidade"], "UFAL")

    def test_upload_csv_com_sala_desconhecida_recusa_sem_criar_sala(self):
        from inventario import leitor_csv
        cabecalho = ",".join(leitor_csv.CABECALHO_LEITURAS)
        csv_conteudo = (
            f"{cabecalho}\n"
            "S_USB,UFAL,Ana,S_USB-v01,Sala Nao Existe,movel_ambiente,25,"
            "2026-10-26 10:00:00.000,2026-10-26 10:02:00.000,120,2026-10-26 10:01:00.000,E280111122223333,70\n"
        ).encode("utf-8")
        resp = self.cliente.post(
            "/relatorio/importar-csv",
            data={"arquivos": (io.BytesIO(csv_conteudo), "leituras_S_USB_v01.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Sala Nao Existe", html)
        self.assertIsNone(
            self.con.execute("SELECT id FROM sala WHERE nome = 'Sala Nao Existe'").fetchone()
        )

    def test_paginas_possuem_timer_auto_fechamento_alertas(self):
        for rota in ("/", "/bens", "/salas", "/relatorio"):
            resp = self.cliente.get(rota)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("iniciarAutoFechamentoAlertas", resp.get_data(as_text=True))

    def test_api_alerta_etiqueta_qr_exibe_em_bens_e_relatorio_e_resolve(self):
        # 1. Registra problema de QR via API (idempotente)
        r1 = self.cliente.post("/api/etiquetas/problema", json={
            "patrimonio": "501",
            "sessao_id": "S_QR",
            "sala": "Lab A",
            "operador": "Rafael",
            "epc_esperado": "E280111122223333",
            "conteudo_lido": "https://exemplo.com/qr-errado",
            "motivo": "QR não contém um EPC válido",
        })
        self.assertEqual(r1.status_code, 201)
        alerta_id = r1.get_json()["id"]

        # Reenvio atualiza o mesmo alerta aberto em vez de duplicar
        r2 = self.cliente.post("/api/etiquetas/problema", json={
            "patrimonio": "501",
            "motivo": "QR com EPC de outro bem após 2 tentativas",
            "conteudo_lido": "E280999988887777",
        })
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["id"], alerta_id)

        # Lista via API
        lista = self.cliente.get("/api/etiquetas/problemas").get_json()
        self.assertEqual(len(lista), 1)
        self.assertEqual(lista[0]["patrimonio"], "501")

        # Aparece na tela /bens com selo Trocar QR e card de alertas
        html_bens = self.cliente.get("/bens").get_data(as_text=True)
        self.assertIn('id="cardAlertasEtiqueta"', html_bens)
        self.assertIn("Trocar QR", html_bens)
        self.assertIn("Marcar trocada", html_bens)

        # Aparece tambem no /relatorio
        self.con.execute(
            "INSERT INTO sessao (id, unidade, operador, inicio, fim, duracao_s) "
            "VALUES ('S_QR', 'UFAL', 'Rafael', '2026-10-26 10:00:00', '2026-10-26 10:05:00', 300)"
        )
        self.con.execute(
            "INSERT INTO varredura (id, sessao_id, numero, sala_id, inicio, fim, duracao_s, "
            "arquivo_origem, importado_em, linhas_brutas) "
            "VALUES ('S_QR-v01', 'S_QR', 1, ?, '2026-10-26 10:00:00', '2026-10-26 10:05:00', 300, 'x.csv', '2026-10-26', 0)",
            (self.sala_id,),
        )
        self.con.commit()
        html_rel = self.cliente.get("/relatorio?sessao=S_QR").get_data(as_text=True)
        self.assertIn("Trocar QR", html_rel)

        # Marcar como trocada resolve o alerta
        r_res = self.cliente.post(f"/etiquetas/resolver/{alerta_id}", follow_redirects=True)
        self.assertEqual(r_res.status_code, 200)
        self.assertIn("marcada como trocada", r_res.get_data(as_text=True))
        self.assertEqual(self.cliente.get("/api/etiquetas/problemas").get_json(), [])

    def test_trocar_epc_do_bem_resolve_alerta_etiqueta_automaticamente(self):
        self.cliente.post("/api/etiquetas/problema", json={
            "patrimonio": "501",
            "motivo": "QR incompatível",
        })
        self.assertEqual(len(self.cliente.get("/api/etiquetas/problemas").get_json()), 1)

        # Edita bem trocando EPC -> resolve automaticamente
        resp = self.cliente.post("/cadastrar", data={
            "patrimonio": "501",
            "descricao": "Notebook",
            "sala": str(self.sala_id),
            "epc": "E280AAAABBBBCCCC",
            "editando": "1",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.cliente.get("/api/etiquetas/problemas").get_json(), [])


if __name__ == "__main__":
    unittest.main()
