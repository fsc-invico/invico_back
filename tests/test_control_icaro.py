"""Tests del export solo-Google-Sheets de Control Icaro.

- ``export`` responde JSON de inmediato y encola la tarea de fondo
  (sin generar el archivo Excel) y rechaza requests sin ``ejercicio``.
- ``_export_to_google_sheets`` sube las 7 hojas de los 3 subreportes
  en background hacia la spreadsheet key del módulo.
- ``_build_df_and_upload`` sanitiza NaN y descarta los id internos.
- Superficie de rutas: crudos/compute + ``/export``.
- ``compute_control_pa6`` depura MAP y el positivo que revierten.
- ``compute_control_comprobantes`` depura MAP y su original (solo SIIF).

Ejecutar desde la raíz del proyecto:

    python -m unittest tests.test_control_icaro -v
"""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock

import pandas as pd
from fastapi import HTTPException

from src.analysis.routes.control_icaro import control_icaro_router
from src.analysis.schemas import ControlIcaroFullFilter, ControlIcaroLiteFilter
from src.analysis.services import ControlIcaroService
from src.analysis.services.control_icaro import SPREADSHEET_KEY_CONTROL_ICARO

HOJAS_ESPERADAS: list[str] = [
    "control_ejecucion_anual_db",
    "control_comprobantes_db",
    "control_pa6_db",
    "siif_comprobantes_db",
    "siif_obras_db",
    "siif_pa6_db",
    "icaro_comprobantes_db",
]


# -------------------------------------------------
def construir_servicio() -> ControlIcaroService:
    """Instancia el servicio con dependencias simuladas (dataclass)."""
    return ControlIcaroService(
        gastos_service=None,
        icaro_service=None,
        rf602_service=None,
        rfondo07tp_service=None,
        rcg01_service=None,
    )


# -------------------------------------------------
class TestExportControlIcaro(unittest.IsolatedAsyncioTestCase):
    """El export solo sube a Google Sheets (sin Excel), en background."""

    # -------------------------------------------------
    async def test_export_responde_json_y_lanza_tarea(self) -> None:
        """Responde JSON de inmediato y lanza la tarea de fondo."""
        servicio = construir_servicio()
        with mock.patch.object(
            servicio,
            "_export_to_google_sheets",
            new=mock.AsyncMock(),
        ) as tarea_mock:
            respuesta = await servicio.export(
                params=ControlIcaroLiteFilter(ejercicio="2024"),
            )
            # Deja avanzar la tarea encolada en el event loop
            await asyncio.sleep(0)

        self.assertIsInstance(respuesta, dict)
        self.assertEqual(respuesta["title"], "Exportación a Google Sheets iniciada")
        self.assertEqual(
            respuesta["spreadsheet_key"], SPREADSHEET_KEY_CONTROL_ICARO
        )
        for hoja in HOJAS_ESPERADAS:
            self.assertIn(hoja, respuesta["detail"])
        tarea_mock.assert_awaited_once()

    # -------------------------------------------------
    async def test_export_requiere_ejercicio(self) -> None:
        """Sin ejercicio se responde 400 (no se encola nada)."""
        servicio = construir_servicio()

        with self.assertRaises(HTTPException) as ctx:
            await servicio.export(params=ControlIcaroLiteFilter())

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("ejercicio", ctx.exception.detail)

    # -------------------------------------------------
    async def test_export_sube_siete_hojas_sin_excel(self) -> None:
        """La tarea de fondo sube las 7 hojas a GS sin construir XLS."""
        import src.analysis.services.control_icaro as service_module

        # El módulo ya ni siquiera importa la respuesta binaria
        self.assertFalse(hasattr(service_module, "StreamingResponse"))

        servicio = construir_servicio()
        with mock.patch(
            "src.analysis.services.control_icaro."
            "upload_multiple_dataframes_to_google_sheets"
        ) as upload_mock, mock.patch.object(
            servicio,
            "get_siif_gastos",
            new=mock.AsyncMock(return_value=[]),
        ), mock.patch.object(
            servicio,
            "get_siif_obras",
            new=mock.AsyncMock(return_value=[]),
        ), mock.patch.object(
            servicio,
            "get_siif_pa6",
            new=mock.AsyncMock(return_value=[]),
        ), mock.patch.object(
            servicio,
            "get_icaro_comprobantes",
            new=mock.AsyncMock(return_value=[]),
        ), mock.patch.object(
            servicio,
            "compute_control_anual",
            new=mock.AsyncMock(return_value=[]),
        ), mock.patch.object(
            servicio,
            "compute_control_comprobantes",
            new=mock.AsyncMock(return_value=[]),
        ), mock.patch.object(
            servicio,
            "compute_control_pa6",
            new=mock.AsyncMock(return_value=[]),
        ):
            await servicio._export_to_google_sheets(
                params=ControlIcaroLiteFilter(ejercicio="2024")
            )

        # Las 7 hojas subidas a Google Sheets, en el orden esperado
        self.assertEqual(upload_mock.call_count, len(HOJAS_ESPERADAS))
        hojas = [call.args[0][0][1] for call in upload_mock.call_args_list]
        self.assertEqual(hojas, HOJAS_ESPERADAS)
        for call in upload_mock.call_args_list:
            self.assertEqual(
                call.kwargs["spreadsheet_key"],
                SPREADSHEET_KEY_CONTROL_ICARO,
            )

    # -------------------------------------------------
    def test_sube_hoja_sin_celdas_nan(self) -> None:
        """_build_df_and_upload sanitiza antes de subir (defensa).

        gspread serializa con ``json.dumps(allow_nan=False)``: una sola
        celda NaN aborta la subida completa y deja la hoja vacía.
        """
        df = pd.DataFrame(
            {
                "id": [1, 2, 3],
                "estructura": ["42100", "42200", None],
                "ejecucion_siif": [100.5, float("nan"), 3.0],
                "ejecucion_icaro": [90.0, None, float("inf")],
            }
        )

        with mock.patch(
            "src.analysis.services.control_icaro."
            "upload_multiple_dataframes_to_google_sheets"
        ) as upload_mock:
            ControlIcaroService._build_df_and_upload(
                df, "control_ejecucion_anual_db"
            )

        df_subido = upload_mock.call_args.args[0][0][0]
        hoja = upload_mock.call_args.args[0][0][1]
        self.assertEqual(hoja, "control_ejecucion_anual_db")
        # Los id internos no viajan a la hoja
        self.assertNotIn("id", df_subido.columns)
        # Misma validación que hace gspread/requests al serializar
        json.dumps(df_subido.values.tolist(), allow_nan=False)
        self.assertIsNone(df_subido["estructura"].tolist()[2])
        self.assertIsNone(df_subido["ejecucion_siif"].tolist()[1])
        self.assertIsNone(df_subido["ejecucion_icaro"].tolist()[2])


# -------------------------------------------------
class TestRutasControlIcaro(unittest.TestCase):
    """La superficie de rutas expone crudos/computes + export."""

    # -------------------------------------------------
    def test_rutas_registradas(self) -> None:
        rutas = {
            (ruta.path, metodo)
            for ruta in control_icaro_router.routes
            for metodo in ruta.methods
        }

        esperadas = {
            ("/controlIcaro/SIIFGastos", "GET"),  # Crudo SIIF gastos
            ("/controlIcaro/computeControlAnual", "GET"),  # Cruce anual
            ("/controlIcaro/computeControlComprobantes", "GET"),
            ("/controlIcaro/computeControlPA6", "GET"),
            ("/controlIcaro/export", "GET"),  # Solo Google Sheets
        }
        faltantes = esperadas - rutas

        self.assertFalse(faltantes, f"Faltan rutas: {sorted(faltantes)}")


# --------------------------------------------------
class Rcg01Falso:
    """rcg01_uejp simulado: devuelve los MAP configurados."""

    def __init__(self, mapas: list) -> None:
        self._mapas = mapas

    async def get_all(self, params) -> list:
        return self._mapas


# --------------------------------------------------
class TestComputeControlPa6DepuraMAP(unittest.IsolatedAsyncioTestCase):
    """compute_control_pa6 depura MAP y el positivo que revierten.

    Sin la depuración, el left merge por ``siif_nro_fondo`` duplica el
    fondo: una fila con el registro positivo y otra con su reversión
    MAP. Ese era el origen de las filas 3 a 6 repetidas de la hoja
    'Control PA6' de Control Icaro.xlsx.
    """

    # --------------------------------------------------
    async def test_filas_repetidas_por_map_desaparecen(self) -> None:
        """El fondo con positivo + MAP desaparece; el sano sobrevive."""
        servicio = ControlIcaroService(
            gastos_service=None,
            icaro_service=None,
            rf602_service=None,
            rfondo07tp_service=None,
            rcg01_service=Rcg01Falso(
                [SimpleNamespace(nro_comprobante="03010/26", nro_origen="01000")]
            ),
        )
        siif_fdos = [
            {
                "ejercicio": 2026,
                "nro_fondo": "00263",
                "mes": "04/2026",
                "ingresos": 4851827.0,
                "saldo": 4851827.0,
            },
            {
                "ejercicio": 2026,
                "nro_fondo": "00291",
                "mes": "04/2026",
                "ingresos": 5200778.21,
                "saldo": 5200778.21,
            },
        ]
        siif_gtos = [
            {  # positivo revertido por el MAP de abajo
                "ejercicio": 2026,
                "nro_comprobante": "02490/26",
                "fuente": "11",
                "importe": 4851827.0,
                "mes": "10/2026",
                "cta_cte": "130832013",
                "cuit": "30566041711",
                "nro_fondo": "00263",
                "clase_reg": "REG",
                "clase_mod": "NOR",
                "nro_entrada": "01000",
            },
            {  # reversión MAP del positivo anterior
                "ejercicio": 2026,
                "nro_comprobante": "03010/26",
                "fuente": "11",
                "importe": -4851827.0,
                "mes": "12/2026",
                "cta_cte": "130832013",
                "cuit": "30566041711",
                "nro_fondo": "00263",
                "clase_reg": "REG",
                "clase_mod": "MAP",
                "nro_entrada": "01001",
            },
            {  # registro sano de otro fondo (sin MAP): sobrevive
                "ejercicio": 2026,
                "nro_comprobante": "02494/26",
                "fuente": "11",
                "importe": 5200778.21,
                "mes": "10/2026",
                "cta_cte": "130832007",
                "cuit": "30632351514",
                "nro_fondo": "00291",
                "clase_reg": "REG",
                "clase_mod": "NOR",
                "nro_entrada": "02000",
            },
        ]
        icaro = [
            {  # PA6 que calza con los 2 fondos de SIIF
                "ejercicio": 2026,
                "nro_comprobante": "00263/26",
                "fuente": "11",
                "importe": 4851827.0,
                "mes": "04/2026",
                "cta_cte": "130832013",
                "cuit": "30566041711",
                "tipo": "PA6",
            },
            {
                "ejercicio": 2026,
                "nro_comprobante": "00291/26",
                "fuente": "11",
                "importe": 5200778.21,
                "mes": "04/2026",
                "cta_cte": "130832007",
                "cuit": "30632351514",
                "tipo": "PA6",
            },
            {  # REG con cuit distinto al de SIIF: la fila queda con error
                "ejercicio": 2026,
                "nro_comprobante": "02494/26",
                "fuente": "11",
                "importe": 5200778.21,
                "mes": "10/2026",
                "cta_cte": "130832007",
                "cuit": "20260375149",
                "tipo": "REG",
            },
        ]

        resultado = await servicio.compute_control_pa6(
            params=ControlIcaroFullFilter(ejercicio=2026),
            siif_fdos=siif_fdos,
            siif_gtos=siif_gtos,
            icaro=icaro,
        )

        nros_fondo = [fila["siif_nro_fondo"] for fila in resultado]
        # El fondo 00263 no deja filas: ni las dos repetidas que
        # generaban el positivo + MAP, ni una huérfana sin registro.
        self.assertNotIn("00263/26", nros_fondo)
        # El registro sano del fondo 00291 sigue visible, una sola vez.
        self.assertEqual(nros_fondo, ["00291/26"])
        self.assertEqual(resultado[0]["siif_nro_reg"], "02494/26")

    # --------------------------------------------------
    async def test_sin_maps_en_rcg01_no_filtra(self) -> None:
        """Sin MAPs en rcg01 no se depura nada (filas sanas intactas)."""
        servicio = ControlIcaroService(
            gastos_service=None,
            icaro_service=None,
            rf602_service=None,
            rfondo07tp_service=None,
            rcg01_service=Rcg01Falso([]),
        )
        siif_fdos = [
            {
                "ejercicio": 2026,
                "nro_fondo": "00291",
                "mes": "04/2026",
                "ingresos": 5200778.21,
                "saldo": 5200778.21,
            },
        ]
        siif_gtos = [
            {
                "ejercicio": 2026,
                "nro_comprobante": "02494/26",
                "fuente": "11",
                "importe": 5200778.21,
                "mes": "10/2026",
                "cta_cte": "130832007",
                "cuit": "30632351514",
                "nro_fondo": "00291",
                "clase_reg": "REG",
                "clase_mod": "NOR",
                "nro_entrada": "02000",
            },
        ]
        icaro = [
            {
                "ejercicio": 2026,
                "nro_comprobante": "00291/26",
                "fuente": "11",
                "importe": 5200778.21,
                "mes": "04/2026",
                "cta_cte": "130832007",
                "cuit": "30632351514",
                "tipo": "PA6",
            },
            {
                "ejercicio": 2026,
                "nro_comprobante": "02494/26",
                "fuente": "11",
                "importe": 5200778.21,
                "mes": "10/2026",
                "cta_cte": "130832007",
                "cuit": "20260375149",
                "tipo": "REG",
            },
        ]

        resultado = await servicio.compute_control_pa6(
            params=ControlIcaroFullFilter(ejercicio=2026),
            siif_fdos=siif_fdos,
            siif_gtos=siif_gtos,
            icaro=icaro,
        )

        self.assertEqual(len(resultado), 1)
        self.assertEqual(resultado[0]["siif_nro_fondo"], "00291/26")
        self.assertEqual(resultado[0]["siif_nro_reg"], "02494/26")


# --------------------------------------------------
class TestComputeControlComprobantesDepuraMAP(unittest.IsolatedAsyncioTestCase):
    """compute_control_comprobantes depura MAP y su original.

    El MAP y el registro positivo que revierte se depuran SOLO del
    lado SIIF. Si Icaro aún conserva el original, su fila queda
    listada como icaro-sin-siif: es una señal para que el usuario
    corrija Icaro (no se depura ese lado).
    """

    # --------------------------------------------------
    async def test_depura_siif_y_alerta_en_icaro(self) -> None:
        """MAP y original salen de SIIF; Icaro los lista como error."""
        servicio = ControlIcaroService(
            gastos_service=None,
            icaro_service=None,
            rf602_service=None,
            rfondo07tp_service=None,
            rcg01_service=Rcg01Falso(
                [SimpleNamespace(nro_comprobante="03010/26", nro_origen="2490")]
            ),
        )
        siif = [
            {  # original revertido por el MAP (también está en Icaro)
                "ejercicio": 2026,
                "nro_comprobante": "02490/26",
                "fuente": "11",
                "importe": 4851827.0,
                "mes": "10/2026",
                "cta_cte": "130832013",
                "cuit": "30566041711",
                "partida": "421",
                "clase_reg": "REG",
                "nro_fondo": "00263",
                "clase_mod": "NOR",
                "nro_entrada": "2490",
            },
            {  # reversión MAP del original anterior
                "ejercicio": 2026,
                "nro_comprobante": "03010/26",
                "fuente": "11",
                "importe": -4851827.0,
                "mes": "12/2026",
                "cta_cte": "130832013",
                "cuit": "30566041711",
                "partida": "421",
                "clase_reg": "REG",
                "nro_fondo": "00263",
                "clase_mod": "MAP",
                "nro_entrada": "3010",
            },
            {  # comprobante sano (cuit distinto a Icaro): sobrevive
                "ejercicio": 2026,
                "nro_comprobante": "02494/26",
                "fuente": "11",
                "importe": 5200778.21,
                "mes": "10/2026",
                "cta_cte": "130832007",
                "cuit": "30632351514",
                "partida": "421",
                "clase_reg": "REG",
                "nro_fondo": "00291",
                "clase_mod": "NOR",
                "nro_entrada": "2494",
            },
        ]
        icaro = [
            {  # contraparte del original: DEBE quedar listada como
                # icaro-sin-siif (señal para corregir Icaro)
                "ejercicio": 2026,
                "nro_comprobante": "02490/26",
                "fuente": "11",
                "importe": 4851827.0,
                "mes": "10/2026",
                "cta_cte": "130832013",
                "cuit": "30566041711",
                "partida": "421",
                "tipo": "REG",
            },
            {  # par sano con cuit erróneo: queda listado
                "ejercicio": 2026,
                "nro_comprobante": "02494/26",
                "fuente": "11",
                "importe": 5200778.21,
                "mes": "10/2026",
                "cta_cte": "130832007",
                "cuit": "20260375149",
                "partida": "421",
                "tipo": "REG",
            },
            {  # solo Icaro: queda listado (error real)
                "ejercicio": 2026,
                "nro_comprobante": "00001/26",
                "fuente": "11",
                "importe": 100.0,
                "mes": "01/2026",
                "cta_cte": "130832005",
                "cuit": "20000000000",
                "partida": "354",
                "tipo": "CYO",
            },
        ]

        resultado = await servicio.compute_control_comprobantes(
            params=ControlIcaroFullFilter(ejercicio=2026),
            siif=siif,
            icaro=icaro,
        )

        nros_siif = {fila["siif_nro"] for fila in resultado}
        nros_icaro = {fila["icaro_nro"] for fila in resultado}
        # El MAP y su original se depuran SOLO del lado SIIF...
        self.assertNotIn("03010/26", nros_siif)
        self.assertNotIn("02490/26", nros_siif)
        # ...pero si Icaro aún conserva el original, queda listado
        # como icaro-sin-siif (el usuario debe corregir Icaro).
        self.assertIn("02490/26", nros_icaro)
        # El comprobante sano y el icaro-sin-siif ajeno siguen listados
        self.assertIn("02494/26", nros_siif)
        self.assertIn("00001/26", nros_icaro)

    # --------------------------------------------------
    async def test_sin_maps_en_rcg01_no_filtra(self) -> None:
        """Sin MAPs en rcg01 el listado no cambia (nada se depura)."""
        servicio = ControlIcaroService(
            gastos_service=None,
            icaro_service=None,
            rf602_service=None,
            rfondo07tp_service=None,
            rcg01_service=Rcg01Falso([]),
        )
        siif = [
            {
                "ejercicio": 2026,
                "nro_comprobante": "02490/26",
                "fuente": "11",
                "importe": 4851827.0,
                "mes": "10/2026",
                "cta_cte": "130832013",
                "cuit": "30566041711",
                "partida": "421",
                "clase_reg": "REG",
                "nro_fondo": "00263",
                "clase_mod": "NOR",
                "nro_entrada": "2490",
            },
            {
                "ejercicio": 2026,
                "nro_comprobante": "03010/26",
                "fuente": "11",
                "importe": -4851827.0,
                "mes": "12/2026",
                "cta_cte": "130832013",
                "cuit": "30566041711",
                "partida": "421",
                "clase_reg": "REG",
                "nro_fondo": "00263",
                "clase_mod": "MAP",
                "nro_entrada": "3010",
            },
        ]
        icaro = [
            {
                "ejercicio": 2026,
                "nro_comprobante": "02490/26",
                "fuente": "11",
                "importe": 4851827.0,
                "mes": "10/2026",
                "cta_cte": "130832013",
                "cuit": "30566041711",
                "partida": "421",
                "tipo": "REG",
            },
        ]

        resultado = await servicio.compute_control_comprobantes(
            params=ControlIcaroFullFilter(ejercicio=2026),
            siif=siif,
            icaro=icaro,
        )

        nros_siif = {fila["siif_nro"] for fila in resultado}
        # Sin MAPs conocidos no se depura nada: el MAP sigue listado
        # (el par original SIIF-Icaro calza y no genera error).
        self.assertIn("03010/26", nros_siif)
        self.assertNotIn("02490/26", nros_siif)


if __name__ == "__main__":
    unittest.main()
