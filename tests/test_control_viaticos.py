"""Tests del patrón generate -> POST de Control Viáticos (persistencia).

Cubre la paridad con los demás controles:

- ``generate`` delega el cómputo on-demand con el ``ejercicio``
  recibido (sin persistir).
- ``add_many`` congela el snapshot con borrado idempotente por
  ejercicio (clave ``[ejercicio, nro_expte]``).
- ``compute_control_rendicion`` arma el cruce (rfondos04 PA3/REV +
  gastos 372/373 + banco 029/040/005) y soporta lados vacíos.
- ``generate_siif_gastos`` normaliza ``grupo`` a 3 dígitos ("3" -> "300")
  para la hoja ``siif_gastos_db``.
- ``generate_banco`` asigna ``NRO_EXPTE_PLACEHOLDER`` cuando el
  concepto no permite extraer el expediente (no se pierde el movimiento).
- ``export`` solo sube a Google Sheets en background (sin Excel).
- Superficie de rutas: snapshot CRUD + ``/generate`` + ``/export``.

Ejecutar desde la raíz del proyecto:

    python -m unittest tests.test_control_viaticos -v
"""

import asyncio
import json
import unittest
from types import SimpleNamespace
from typing import Any, List
from unittest import mock

import pandas as pd
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError

from src.analysis.routes.control_viaticos import control_viaticos_router
from src.analysis.schemas import (
    ControlViaticosFilter,
    ControlViaticosGenerateFilter,
    ControlViaticosLiteFilter,
    ControlViaticosRendicionReport,
)
from src.analysis.services import ControlViaticosService
from src.analysis.services.control_viaticos import (
    NRO_EXPTE_PLACEHOLDER,
    SPREADSHEET_KEY_CONTROL_VIATICOS,
)


# -------------------------------------------------
class RepositorioFalso:
    """Repositorio en memoria que registra las operaciones de add_many."""

    def __init__(self, filas_previas: int = 3) -> None:
        self.filas_previas = filas_previas
        self.deleted_filters: List[dict] = []
        self.deleted_all_llamado = False
        self.saved: List[Any] = []

    # -------------------------------------------------
    async def count_by_fields(self, filters: dict) -> int:
        return self.filas_previas

    # -------------------------------------------------
    async def delete_by_fields(self, filters: dict) -> int:
        self.deleted_filters.append(filters)
        return self.filas_previas

    # -------------------------------------------------
    async def delete_all(self) -> int:
        self.deleted_all_llamado = True
        return 0

    # -------------------------------------------------
    async def save_all(self, validated: List[Any]) -> SimpleNamespace:
        self.saved.extend(validated)
        return SimpleNamespace(inserted_ids=list(range(len(validated))))


# -------------------------------------------------
def construir_servicio(repository: RepositorioFalso) -> ControlViaticosService:
    """Instancia el servicio con dependencias simuladas (dataclass)."""
    return ControlViaticosService(
        control_rendicion_repo=repository,
        rfondos04_service=None,
        gastos_service=None,
        banco_service=None,
    )


# -------------------------------------------------
def fila_valida(ejercicio: int) -> dict:
    return {
        "ejercicio": ejercicio,
        "nro_expte": "9000012024",
        "siif_nro_fondo": "F1",
        "siif_anticipo": 100.0,
        "siif_rendicion": -70.0,
        "siif_reversion": -30.0,
        "siif_saldo_anticipo": 0.0,
        "siif_reembolso": 10.0,
        "siif_egreso_total": 80.0,
        "sscc_anticipo": 100.0,
        "sscc_reversion": 0.0,
        "sscc_reembolso": 0.0,
        "sscc_egreso_total": 100.0,
        "dif_egreso_total": -20.0,
    }


# -------------------------------------------------
class _DocFalso:
    """Documento crudo del banco con la interfaz ``model_dump``."""

    def __init__(self, datos: dict) -> None:
        self._datos = datos

    def model_dump(self, by_alias: bool = False) -> dict:
        return self._datos


# -------------------------------------------------
class _BancoServiceFalso:
    """Servicio de banco que devuelve una lista fija de documentos."""

    def __init__(self, documentos: List[_DocFalso]) -> None:
        self.documentos = documentos

    async def get_all(self, params: Any) -> List[_DocFalso]:
        return self.documentos


# -------------------------------------------------
class TestGenerateControlViaticos(unittest.IsolatedAsyncioTestCase):
    """El endpoint /generate arma el cruce on-demand sin persistir."""

    # -------------------------------------------------
    async def test_generate_delega_en_compute(self) -> None:
        """generate llama a compute_control_rendicion con el ejercicio."""
        servicio = construir_servicio(RepositorioFalso())
        filas_esperadas = [fila_valida(2024)]

        with mock.patch.object(
            servicio,
            "compute_control_rendicion",
            new=mock.AsyncMock(return_value=filas_esperadas),
        ) as compute_mock:
            resultado = await servicio.generate(
                ControlViaticosGenerateFilter(ejercicio=2024)
            )

        self.assertEqual(resultado, filas_esperadas)
        compute_mock.assert_awaited_once()
        params = compute_mock.await_args.kwargs["params"]
        self.assertEqual(params.ejercicio, 2024)

    # -------------------------------------------------
    async def test_compute_requiere_ejercicio(self) -> None:
        """compute_control_rendicion avisa si falta el ejercicio."""
        servicio = construir_servicio(RepositorioFalso())
        params = ControlViaticosFilter(ejercicio=None)

        with self.assertRaises(ValueError):
            await servicio.compute_control_rendicion(params=params)


# -------------------------------------------------
class TestComputeControlViaticos(unittest.IsolatedAsyncioTestCase):
    """El cruce arma rfondos04 + gastos 372/373 + banco 029/040/005."""

    # -------------------------------------------------
    async def test_compute_cruce_happy_path(self) -> None:
        """Verifica las derivadas del cruce (saldo, egreso total, dif)."""
        servicio = construir_servicio(RepositorioFalso())
        fondos = pd.DataFrame(
            [
                {"nro_fondo": "F1", "tipo_comprobante": "PA3", "importe": 100.0},
                {"nro_fondo": "F1", "tipo_comprobante": "REV", "importe": 30.0},
            ]
        )
        banco = pd.DataFrame(
            [
                {
                    "nro_expte": "9000012024",
                    "cod_imputacion": "029",
                    "importe": 100.0,
                }
            ]
        )
        gastos = pd.DataFrame(
            [
                {
                    "ejercicio": 2024,
                    "nro_expte": "9000012024",
                    "nro_fondo": "F1",
                    "partida": "372",
                    "importe": 70.0,
                },
                {
                    "ejercicio": 2024,
                    "nro_expte": "9000012024",
                    "nro_fondo": None,
                    "partida": "373",
                    "importe": 10.0,
                },
            ]
        )

        with mock.patch.object(
            servicio,
            "generate_siif_fondo",
            new=mock.AsyncMock(return_value=fondos),
        ), mock.patch.object(
            servicio,
            "generate_banco",
            new=mock.AsyncMock(return_value=banco),
        ), mock.patch.object(
            servicio,
            "generate_siif_gastos",
            new=mock.AsyncMock(return_value=gastos),
        ):
            filas = await servicio.compute_control_rendicion(
                params=ControlViaticosFilter(ejercicio=2024)
            )

        self.assertEqual(len(filas), 1)
        fila = filas[0]
        self.assertEqual(fila["ejercicio"], 2024)
        self.assertEqual(fila["nro_expte"], "9000012024")
        self.assertEqual(fila["siif_nro_fondo"], "F1")
        self.assertEqual(fila["siif_anticipo"], 100.0)
        self.assertEqual(fila["siif_reversion"], -30.0)
        self.assertEqual(fila["siif_rendicion"], -70.0)
        self.assertEqual(fila["siif_reembolso"], 10.0)
        self.assertEqual(fila["siif_saldo_anticipo"], 0.0)  # 100 + (-30) + (-70)
        self.assertEqual(fila["siif_egreso_total"], 80.0)  # 100 + (-30) + 10
        self.assertEqual(fila["sscc_egreso_total"], 100.0)
        self.assertEqual(fila["dif_egreso_total"], -20.0)  # 80 - 100

    # -------------------------------------------------
    async def test_generate_mantiene_filas_solo_sscc_en_la_serializacion(
        self,
    ) -> None:
        """La serialización de /generate (response_model, sin
        exclude_none) no elimina las filas sscc sin contraparte en SIIF:
        validan contra el modelo, conservan sus importes y todas las
        filas llegan al cliente con ``siif_nro_fondo`` explícito (null
        cuando el expediente no tiene fondo SIIF)."""
        servicio = construir_servicio(RepositorioFalso())
        fondos = pd.DataFrame(
            [{"nro_fondo": "F1", "tipo_comprobante": "PA3", "importe": 100.0}]
        )
        gastos = pd.DataFrame(
            [
                {
                    "ejercicio": 2024,
                    "nro_expte": "9000012024",
                    "nro_fondo": "F1",
                    "partida": "372",
                    "importe": 60.0,
                }
            ]
        )
        banco = pd.DataFrame(
            [
                {"nro_expte": "9000012024", "cod_imputacion": "029", "importe": 30.0},
                # Sin contraparte en SIIF (rendición aún no registrada).
                {"nro_expte": "90009992024", "cod_imputacion": "040", "importe": 25.0},
            ]
        )

        with mock.patch.object(
            servicio, "generate_siif_fondo", new=mock.AsyncMock(return_value=fondos)
        ), mock.patch.object(
            servicio, "generate_siif_gastos", new=mock.AsyncMock(return_value=gastos)
        ), mock.patch.object(
            servicio, "generate_banco", new=mock.AsyncMock(return_value=banco)
        ):
            filas = await servicio.compute_control_rendicion(
                params=ControlViaticosFilter(ejercicio=2024)
            )

        # Replica exactamente lo que hace la ruta /generate con su
        # response_model (sin exclude_none): todas las filas llegan con
        # la clave siif_nro_fondo, en null cuando no hay fondo SIIF.
        adaptador: TypeAdapter = TypeAdapter(List[ControlViaticosRendicionReport])
        validadas = adaptador.validate_python(filas)
        salida = adaptador.dump_python(validadas, exclude_none=False)

        self.assertEqual(len(salida), 2)
        solo_sscc = next(s for s in salida if s["nro_expte"] == "90009992024")
        self.assertEqual(solo_sscc["sscc_egreso_total"], 25.0)
        self.assertEqual(solo_sscc["siif_egreso_total"], 0.0)
        # La clave SIEMPRE presente: null explícito, nunca ausente
        # (filas sin la clave se perdían en el pipeline cliente -> POST).
        self.assertIn("siif_nro_fondo", solo_sscc)
        self.assertIsNone(solo_sscc["siif_nro_fondo"])
        # La fila con fondo SIIF la conserva.
        con_fondo = next(s for s in salida if s["nro_expte"] == "9000012024")
        self.assertEqual(con_fondo["siif_nro_fondo"], "F1")

    # -------------------------------------------------
    async def test_compute_con_lados_vacios_devuelve_vacio(self) -> None:
        """Sin datos de ningún sistema el cruce no truena y devuelve []."""
        servicio = construir_servicio(RepositorioFalso())

        with mock.patch.object(
            servicio,
            "generate_siif_fondo",
            new=mock.AsyncMock(return_value=pd.DataFrame()),
        ), mock.patch.object(
            servicio,
            "generate_banco",
            new=mock.AsyncMock(return_value=pd.DataFrame()),
        ), mock.patch.object(
            servicio,
            "generate_siif_gastos",
            new=mock.AsyncMock(return_value=pd.DataFrame()),
        ):
            filas = await servicio.compute_control_rendicion(
                params=ControlViaticosFilter(ejercicio=2024)
            )

        self.assertEqual(filas, [])


# -------------------------------------------------
class TestGenerateSiifGastosControlViaticos(unittest.IsolatedAsyncioTestCase):
    """generate_siif_gastos normaliza 'grupo' a 3 dígitos para la hoja."""

    # -------------------------------------------------
    async def test_grupo_se_exporta_con_los_dos_ceros(self) -> None:
        """El SIIF guarda '3'; la hoja siif_gastos_db debe llevar '300'."""
        servicio = construir_servicio(RepositorioFalso())
        servicio.gastos_service = SimpleNamespace(
            get_joined_with_rcg01_uejp=mock.AsyncMock(
                return_value=[
                    {
                        "ejercicio": 2024,
                        "partida": "372",
                        "grupo": "3",
                        "importe": 70.0,
                    },
                    {
                        "ejercicio": 2024,
                        "partida": "373",
                        "grupo": None,
                        "importe": 10.0,
                    },
                ]
            )
        )

        df = await servicio.generate_siif_gastos(ejercicio=2024)

        self.assertEqual(df["grupo"].tolist()[0], "300")
        # Un grupo nulo no rompe la concatenación y sigue siendo nulo
        self.assertTrue(pd.isna(df["grupo"].tolist()[1]))

    # -------------------------------------------------
    async def test_sin_gastos_del_ejercicio_devuelve_vacio(self) -> None:
        """Sin datos crudos la hoja se sube vacía sin truenos."""
        servicio = construir_servicio(RepositorioFalso())
        servicio.gastos_service = SimpleNamespace(
            get_joined_with_rcg01_uejp=mock.AsyncMock(return_value=[])
        )

        df = await servicio.generate_siif_gastos(ejercicio=2024)

        self.assertTrue(df.empty)


# -------------------------------------------------
class TestGenerateBancoControlViaticos(unittest.IsolatedAsyncioTestCase):
    """generate_banco extrae el nro_expte del concepto del banco."""

    # -------------------------------------------------
    async def test_sin_expte_extraible_usa_placeholder(self) -> None:
        """Un concepto sin "EXP ..." no pierde el movimiento: se le
        asigna ``NRO_EXPTE_PLACEHOLDER`` (para la hoja sscc_db y el
        cruce), mientras que el concepto con expediente se transforma
        al formato 900 + 5 dígitos + año."""
        documentos = [
            _DocFalso(
                {
                    "concepto": "PAGO SIN EXPEDIENTE",
                    "importe": -10.0,
                    "cod_imputacion": "029",
                }
            ),
            _DocFalso(
                {
                    "concepto": "PAGO EXP 123 24",
                    "importe": -20.0,
                    "cod_imputacion": "040",
                }
            ),
        ]
        servicio = construir_servicio(RepositorioFalso())
        servicio.banco_service = _BancoServiceFalso(documentos)

        df = await servicio.generate_banco(ejercicio=2024)

        self.assertEqual(len(df), 2)
        sin_expte = df.loc[df["concepto"] == "PAGO SIN EXPEDIENTE"].iloc[0]
        self.assertEqual(sin_expte["nro_expte"], NRO_EXPTE_PLACEHOLDER)
        # Los importes se invierten (en el banco salen negativos).
        self.assertEqual(sin_expte["importe"], 10.0)

        con_expte = df.loc[df["concepto"] == "PAGO EXP 123 24"].iloc[0]
        self.assertEqual(con_expte["nro_expte"], "900001232024")
        self.assertEqual(con_expte["importe"], 20.0)

    # -------------------------------------------------
    async def test_acepta_exp_y_expte(self) -> None:
        """La extracción acepta tanto "EXP" como "EXPTE" (cualquier
        combinación de mayúsculas/minúsculas), con y sin espacio antes
        de los dígitos."""
        documentos = [
            _DocFalso({"concepto": "PAGO EXP 111 22", "importe": -1.0}),
            _DocFalso({"concepto": "PAGO EXPTE 333 24", "importe": -2.0}),
            _DocFalso({"concepto": "anticipo exp 555 23", "importe": -3.0}),
            _DocFalso({"concepto": "PAGO EXPTE777 24", "importe": -4.0}),
        ]
        servicio = construir_servicio(RepositorioFalso())
        servicio.banco_service = _BancoServiceFalso(documentos)

        df = await servicio.generate_banco(ejercicio=2024)

        por_concepto = dict(zip(df["concepto"], df["nro_expte"]))
        self.assertEqual(por_concepto["PAGO EXP 111 22"], "900001112022")
        self.assertEqual(por_concepto["PAGO EXPTE 333 24"], "900003332024")
        self.assertEqual(por_concepto["anticipo exp 555 23"], "900005552023")
        self.assertEqual(por_concepto["PAGO EXPTE777 24"], "900007772024")


# -------------------------------------------------
class TestAddManyControlViaticos(unittest.IsolatedAsyncioTestCase):
    """POST /controlViaticos congela el snapshot (borrado por ejercicio)."""

    # -------------------------------------------------
    async def test_add_many_borra_por_ejercicio_y_persiste(self) -> None:
        repository = RepositorioFalso(filas_previas=3)
        servicio = construir_servicio(repository)

        resumen = await servicio.add_many(data=[fila_valida(2024)])

        self.assertEqual(resumen.deleted, 3)
        self.assertEqual(resumen.added, 1)
        self.assertEqual(resumen.errors, [])
        self.assertEqual(repository.deleted_filters, [{"ejercicio": 2024}])
        self.assertFalse(repository.deleted_all_llamado)
        self.assertIsInstance(repository.saved[0], ControlViaticosRendicionReport)

    # -------------------------------------------------
    async def test_add_many_sin_filas_validas_lanza_400(self) -> None:
        """Si ninguna fila valida, add_many responde 400 y no persiste."""
        repository = RepositorioFalso()
        servicio = construir_servicio(repository)
        invalida = {"ejercicio": 2024, "nro_expte": "9000012024"}  # faltan importes

        with self.assertRaises(HTTPException) as ctx:
            await servicio.add_many(data=[invalida])

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("No se encontraron registros válidos", ctx.exception.detail)
        self.assertEqual(len(repository.saved), 0)
        self.assertEqual(repository.deleted_filters, [])


# -------------------------------------------------
class TestExportControlViaticos(unittest.IsolatedAsyncioTestCase):
    """El export solo sube a Google Sheets (sin Excel), en background."""

    # -------------------------------------------------
    async def test_export_responde_json_y_lanza_tarea(self) -> None:
        """Responde JSON de inmediato y lanza la tarea de fondo (create_task)."""
        servicio = construir_servicio(RepositorioFalso())
        with mock.patch.object(
            servicio,
            "_export_to_google_sheets",
            new=mock.AsyncMock(),
        ) as tarea_mock:
            respuesta = await servicio.export(
                params=ControlViaticosLiteFilter(ejercicio=2024),
            )
            # Deja avanzar la tarea encolada en el event loop
            await asyncio.sleep(0)

        self.assertIsInstance(respuesta, dict)
        self.assertEqual(respuesta["title"], "Exportación a Google Sheets iniciada")
        self.assertEqual(
            respuesta["spreadsheet_key"], SPREADSHEET_KEY_CONTROL_VIATICOS
        )
        self.assertIn("control_rendicion_db", respuesta["detail"])
        self.assertIn("siif_fondos_db", respuesta["detail"])
        self.assertIn("siif_gastos_db", respuesta["detail"])
        self.assertIn("sscc_db", respuesta["detail"])
        tarea_mock.assert_awaited_once()

    # -------------------------------------------------
    async def test_export_sube_cuatro_hojas_sin_excel(self) -> None:
        """La tarea de fondo sube exactamente las 4 hojas pedidas."""
        servicio = construir_servicio(RepositorioFalso())
        with mock.patch(
            "src.analysis.services.control_viaticos."
            "upload_multiple_dataframes_to_google_sheets"
        ) as upload_mock, mock.patch.object(
            servicio,
            "get_all",
            new=mock.AsyncMock(return_value=[]),
        ), mock.patch.object(
            servicio,
            "compute_control_rendicion",
            new=mock.AsyncMock(return_value=[fila_valida(2024)]),
        ), mock.patch.object(
            servicio,
            "generate_siif_fondo",
            new=mock.AsyncMock(return_value=pd.DataFrame()),
        ), mock.patch.object(
            servicio,
            "generate_siif_gastos",
            new=mock.AsyncMock(return_value=pd.DataFrame()),
        ), mock.patch.object(
            servicio,
            "generate_banco",
            new=mock.AsyncMock(return_value=pd.DataFrame()),
        ):
            await servicio._export_to_google_sheets(
                params=ControlViaticosLiteFilter(ejercicio=2024)
            )

        self.assertEqual(upload_mock.call_count, 4)
        hojas = [call.args[0][0][1] for call in upload_mock.call_args_list]
        self.assertEqual(
            hojas,
            [
                "control_rendicion_db",
                "siif_fondos_db",
                "siif_gastos_db",
                "sscc_db",
            ],
        )
        for call in upload_mock.call_args_list:
            self.assertEqual(
                call.kwargs["spreadsheet_key"], SPREADSHEET_KEY_CONTROL_VIATICOS
            )

    # -------------------------------------------------
    async def test_hoja_control_rendicion_respeta_el_orden_de_la_grilla(
        self,
    ) -> None:
        """La hoja sube primero las diferencias y luego por nro_expte.

        Mismo criterio que la grilla del frontend
        (``_ordenar_control_viaticos``): filas con ``dif_egreso_total``
        distinto de cero primero, ordenadas por valor absoluto
        descendente (-5500 y 5500 contiguas) y, después, las filas sin
        diferencia; en ambos grupos, ``nro_expte`` de menor a mayor.
        """

        def fila(nro_expte: str, dif: float) -> dict:
            datos = fila_valida(2024)
            datos["nro_expte"] = nro_expte
            datos["dif_egreso_total"] = dif
            return datos

        filas = [
            fila("90000052024", 0.0),
            fila("90000012024", 5500.0),
            fila("90000022024", -5500.0),
            fila("90000032024", -10.0),
            fila("90000042024", 0.0),
        ]
        servicio = construir_servicio(RepositorioFalso())

        with mock.patch(
            "src.analysis.services.control_viaticos."
            "upload_multiple_dataframes_to_google_sheets"
        ) as upload_mock, mock.patch.object(
            servicio,
            "get_all",
            new=mock.AsyncMock(return_value=[]),
        ), mock.patch.object(
            servicio,
            "compute_control_rendicion",
            new=mock.AsyncMock(return_value=filas),
        ), mock.patch.object(
            servicio,
            "generate_siif_fondo",
            new=mock.AsyncMock(return_value=pd.DataFrame()),
        ), mock.patch.object(
            servicio,
            "generate_siif_gastos",
            new=mock.AsyncMock(return_value=pd.DataFrame()),
        ), mock.patch.object(
            servicio,
            "generate_banco",
            new=mock.AsyncMock(return_value=pd.DataFrame()),
        ):
            await servicio._export_to_google_sheets(
                params=ControlViaticosLiteFilter(ejercicio=2024)
            )

        # La primera hoja subida es control_rendicion_db
        hoja_control = upload_mock.call_args_list[0].args[0][0]
        df_subido = hoja_control[0]
        self.assertEqual(hoja_control[1], "control_rendicion_db")
        self.assertEqual(
            df_subido["nro_expte"].tolist(),
            [
                "90000012024",  # dif +5500 (mayor absoluto)
                "90000022024",  # dif -5500 (contigua a la anterior)
                "90000032024",  # dif -10
                "90000042024",  # sin dif -> por nro_expte
                "90000052024",  # sin dif -> por nro_expte
            ],
        )
        # Las columnas auxiliares de orden no llegan a la hoja
        self.assertNotIn("_abs_dif", df_subido.columns)
        self.assertNotIn("_tiene_dif", df_subido.columns)

    # -------------------------------------------------
    def test_sube_hojas_sin_celdas_nan(self) -> None:
        """_build_df_and_upload sanitiza antes de subir (defensa).

        gspread serializa con ``json.dumps(allow_nan=False)``: una sola
        celda NaN aborta la subida completa y deja la hoja vacía.
        """
        df = pd.DataFrame(
            {
                "id": [1, 2, 3],
                "partida": ["372", "373", None],
                "importe": [100.5, float("nan"), 3.0],
                "glosa": ["Rendicion", None, float("inf")],
            }
        )

        with mock.patch(
            "src.analysis.services.control_viaticos."
            "upload_multiple_dataframes_to_google_sheets"
        ) as upload_mock:
            ControlViaticosService._build_df_and_upload(df, "siif_gastos_db")

        df_subido = upload_mock.call_args.args[0][0][0]
        hoja = upload_mock.call_args.args[0][0][1]
        self.assertEqual(hoja, "siif_gastos_db")
        # Los id internos no viajan a la hoja
        self.assertNotIn("id", df_subido.columns)
        # Misma validación que hace gspread/requests al serializar
        json.dumps(df_subido.values.tolist(), allow_nan=False)
        self.assertIsNone(df_subido["partida"].tolist()[2])
        self.assertIsNone(df_subido["importe"].tolist()[1])
        self.assertIsNone(df_subido["glosa"].tolist()[2])


# -------------------------------------------------
class TestFiltrosControlViaticos(unittest.TestCase):
    """Los filtros conservan el contrato de las rutas."""

    # -------------------------------------------------
    def test_filter_convierte_ejercicio_a_int_para_mongo(self) -> None:
        """El query param llega como string del front y se compara como int."""
        filtro = ControlViaticosFilter(ejercicio="2024")

        self.assertEqual(filtro.get_full_filter(), {"ejercicio": 2024})

    # -------------------------------------------------
    def test_filter_sin_ejercicio_no_filtra(self) -> None:
        """Sin ejercicio (filtro limpio) el Get All no agrega restricción."""
        filtro = ControlViaticosFilter()

        self.assertEqual(filtro.get_full_filter(), {})

    # -------------------------------------------------
    def test_generate_filter_requiere_ejercicio(self) -> None:
        """/generate sin ejercicio debe rechazarse en la validación."""
        with self.assertRaises(ValidationError):
            ControlViaticosGenerateFilter()


# -------------------------------------------------
class TestRutasControlViaticos(unittest.TestCase):
    """La superficie de rutas expone snapshot CRUD + generate + export."""

    # -------------------------------------------------
    def test_rutas_registradas(self) -> None:
        rutas = {
            (ruta.path, metodo)
            for ruta in control_viaticos_router.routes
            for metodo in ruta.methods
        }

        esperadas = {
            ("/controlViaticos", "GET"),  # Get All (snapshot persistido)
            ("/controlViaticos", "POST"),  # Add Many (congela el snapshot)
            ("/controlViaticos", "DELETE"),  # Delete Many
            ("/controlViaticos/generate", "GET"),  # Cruce on-demand
            ("/controlViaticos/export", "GET"),  # Solo Google Sheets
        }
        faltantes = esperadas - rutas

        self.assertFalse(faltantes, f"Faltan rutas: {sorted(faltantes)}")


if __name__ == "__main__":
    unittest.main()