__all__ = ["ControlViaticosService", "ControlViaticosServiceDependency"]

import asyncio
import re
from dataclasses import dataclass
from typing import Annotated, Any, List, Optional

import numpy as np
import pandas as pd
from fastapi import Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ...config import logger
from ...siif.schemas import GtoRpa03gFullFilter, Rfondos04FullFilter
from ...siif.services import GtoRpa03gServiceDependency, Rfondos04ServiceDependency
from ...sscc.schemas import BancoINVICOFullFilter
from ...sscc.services import BancoINVICOServiceDependency
from ...utils import (
    BaseService,
    RouteReturnSchema,
    sanitize_dataframe_for_json_with_datetime,
    sync_validated_to_repository,
    upload_multiple_dataframes_to_google_sheets,
    validate_and_extract_data_from_list,
)
from ..repositories.control_viaticos import (
    ControlViaticosRendicionRepositoryDependency,
)
from ..schemas.control_viaticos import (
    ControlViaticosFilter,
    ControlViaticosGenerateFilter,
    ControlViaticosLiteFilter,
    ControlViaticosRendicionDocument,
    ControlViaticosRendicionReport,
)

SPREADSHEET_KEY_CONTROL_VIATICOS: str = "1alo5UBd7YRIBhSXqfo_c5Lz8JBfU3CXrVC0XOmtiH8c"

# nro_expte de los movimientos del banco cuyo ``concepto`` no permite
# extraer el expediente (None/NaN). El ``groupby`` descarta las claves
# NaN, así que se agrupan bajo este placeholder para no perderlos del
# cruce (llegan con las columnas ``siif_`` en 0).
NRO_EXPTE_PLACEHOLDER: str = "000000000000"

# Sufijo del nro_expte sintético de los comprobantes de SIIF fondos
# (PA3/REV) sin contraparte en SIIF gastos: cada uno queda en su propia
# fila con clave única "<nro_fondo> SIN RENDIR" (p.ej. "1105 SIN RENDIR")
# en vez de perderse o de agruparse todos en una sola fila.
NRO_EXPTE_SIN_RENDIR_SUFFIX: str = " SIN RENDIR"

# Serializa las exportaciones para que dos tareas simultáneas no
# intercaleen sus chunks dentro de la misma hoja.
_export_lock: asyncio.Lock = asyncio.Lock()


@dataclass
# -------------------------------------------------
class ControlViaticosService(
    BaseService[
        ControlViaticosRendicionReport,
        ControlViaticosRendicionDocument,
        ControlViaticosFilter,
        ControlViaticosLiteFilter,
    ]
):
    control_rendicion_repo: ControlViaticosRendicionRepositoryDependency
    rfondos04_service: Rfondos04ServiceDependency
    gastos_service: GtoRpa03gServiceDependency
    banco_service: BancoINVICOServiceDependency

    def __post_init__(self):
        # Como usamos @dataclass, el __init__ se genera solo.
        # Usamos __post_init__ para pasarle los datos a la clase base:
        # de ahí salen get_all (Get All / snapshot) y delete_many
        # (Delete) que registra el GenericRouterFactory.
        super().__init__(
            repository=self.control_rendicion_repo,
            filter_schema=ControlViaticosFilter,
        )

    # -------------------------------------------------
    async def add_many(
        self, data: List[ControlViaticosRendicionReport]
    ) -> RouteReturnSchema:
        """Persiste el cruce (snapshot) con borrado idempotente por ejercicio.

        Es la contraparte del ``GET /generate``: el frontend arma el
        cruce on-demand y luego llama aquí para congelarlo en la
        colección ``control_viaticos`` (patrón generate ->
        POST de los demás controles).
        """
        try:
            validation_result = validate_and_extract_data_from_list(
                data_list=data,
                model=ControlViaticosRendicionReport,
                field_id=["ejercicio", "nro_expte"],  # Clave de la fila
            )

            # 🔥 CONTROL CRÍTICO: Si no hay registros válidos, lanzamos un 400 Bad Request.
            # (Asumo que validation_result.validated es una lista vacía o None cuando falla todo)
            if not validation_result.validated:
                # Si validation_result tiene una lista de errores detallados, los exponemos al frontend
                detail_msg = "No se encontraron registros válidos para procesar."
                if hasattr(validation_result, "errors") and validation_result.errors:
                    # Formateamos los primeros errores para no saturar el log pero dar contexto claro
                    detail_msg += f" Errores detectados: {validation_result.errors[:2]}"

                raise HTTPException(status_code=400, detail=detail_msg)

            # 2. Determinar filtro de borrado (Idempotencia)
            # A esta altura ya es 100% seguro que al menos hay un registro válido en el índice [0]
            ejercicio_detectado = validation_result.validated[0].ejercicio
            delete_filter = {"ejercicio": ejercicio_detectado}

            return await sync_validated_to_repository(
                repository=self.control_rendicion_repo,
                validation=validation_result,
                delete_filter=delete_filter,
                title="Sincronización Control Viáticos Rendición",
                label="Control Viáticos Rendición",
                logger=logger,
            )

        except HTTPException:
            # Respeta el 400 de "sin registros válidos" (no lo envuelve en 500)
            raise
        except Exception as e:
            self._handle_error("Error durante el proceso de add_many", e)

    # -------------------------------------------------
    async def generate(
        self, params: ControlViaticosGenerateFilter
    ) -> List[ControlViaticosRendicionReport]:
        """Cruce Anticipo/Rendición de Viáticos on-demand (sin persistir;
        el snapshot lo congela el POST posterior).

        Args:
            params: Filtro con el ``ejercicio`` a recalcular.

        Returns:
            Filas del cruce validadas como ``ControlViaticosRendicionReport``.

        Raises:
            ValueError: Si falta el parámetro ``ejercicio``.
        """
        if params.ejercicio is None:
            raise ValueError("El parámetro 'ejercicio' es obligatorio.")

        compute_params = ControlViaticosFilter(ejercicio=params.ejercicio)
        return await self.compute_control_rendicion(params=compute_params)

    # --------------------------------------------------
    async def generate_siif_fondo(self, ejercicio: int) -> pd.DataFrame:
        """SIIF rfondos04: anticipo (PA3) y reversión (REV) del ejercicio.

        Returns:
            DataFrame crudo de rfondos04 sin el id interno de Mongo.
        """
        params = Rfondos04FullFilter(ejercicio=str(ejercicio), limit=None)
        params.set_extra_filter({"tipo_comprobante": {"$in": ["PA3", "REV"]}})
        data = await self.rfondos04_service.get_all(params=params)
        df = pd.DataFrame([d.model_dump(by_alias=True) for d in data])
        return df.drop(columns=["id"], errors="ignore")

    # --------------------------------------------------
    async def generate_siif_gastos(self, ejercicio: int) -> pd.DataFrame:
        """SIIF gto_rpa03g unido con rcg01_uejp: partidas 372 (rendición)
        y 373 (reembolso) del ejercicio.

        El SIIF persiste ``grupo`` con un solo dígito (``GrupoPartidaSIIF``:
        "3" = servicios); para la hoja ``siif_gastos_db`` se lo pasa al
        código de 3 dígitos agregándole "00" al final ("3" -> "300"),
        igual que ``control_haberes`` y ``control_honorarios``.

        Returns:
            DataFrame con las columnas de gastos (vacío si no hay datos).
        """
        params = GtoRpa03gFullFilter(ejercicio=str(ejercicio), limit=None)
        params.set_extra_filter({"partida": {"$in": ["372", "373"]}})
        data = await self.gastos_service.get_joined_with_rcg01_uejp(params=params)
        df = pd.DataFrame(data).drop(columns=["id"], errors="ignore")
        if df.empty or "grupo" not in df.columns:
            return df

        df["grupo"] = df["grupo"].map(self._normalizar_grupo)
        return df

    # --------------------------------------------------
    @staticmethod
    def _normalizar_grupo(valor: Any) -> Any:
        """Pasa el grupo de 1 dígito del SIIF a código de 3 dígitos.

        ``control_haberes`` y ``control_honorarios`` hacen
        ``df["grupo"] + "00"`` sobre los mismos gastos del SIIF; acá se
        aplica el mismo criterio pero tolerando nulos (None/NaN se
        conservan tal cual y el saneador JSON los vuelve ``None``).

        Args:
            valor: Celda de ``grupo`` (str, None o NaN).

        Returns:
            El grupo con "00" al final, o el valor sin modificar si no
            es string.
        """
        return valor + "00" if isinstance(valor, str) else valor

    # --------------------------------------------------
    async def generate_banco(self, ejercicio: int) -> pd.DataFrame:
        """Banco INVICO: pagos de viáticos de la cta_cte 130832-02 con
        imputaciones 029 (anticipo), 040 (reembolso) y 005 (reversión).

        Reproduce la transformación del script original de invicofapy:
        importes con signo negativo y ``nro_expte`` extraído del campo
        ``concepto``; cuando el concepto no permite extraerlo se le
        asigna ``NRO_EXPTE_PLACEHOLDER`` para no perder el movimiento.

        Returns:
            DataFrame crudo transformado (vacío si no hay datos).
        """
        params = BancoINVICOFullFilter(ejercicio=str(ejercicio), limit=None)
        params.set_extra_filter(
            {
                "cta_cte": "130832-02",
                "cod_imputacion": {"$in": ["029", "040", "005"]},
            }
        )
        data = await self.banco_service.get_all(params=params)
        df = pd.DataFrame([d.model_dump(by_alias=True) for d in data])
        if df.empty:
            return df

        df = df.copy()
        df["importe"] = df["importe"] * (-1)
        df["new_concepto"] = df["concepto"].str.replace(".", "")
        df["nro_expte"] = df["new_concepto"].str.extract(
            # "EXP" o "EXPTE" (el "TE" es opcional), sin distinguir
            # mayúsculas/minúsculas; "EXPEDIENTE" sin números no matchea.
            r"EXP(?:TE)?\s*(\d+\s*\d+\s*\d+)\s*",
            flags=re.IGNORECASE,
        )[0]
        df = df.drop(["new_concepto"], axis=1)
        df["nro_expte"] = df["nro_expte"].apply(self._transform_nro_expte)
        # Conceptos sin expediente extraíble quedan en None/NaN: se les
        # asigna el placeholder para que el movimiento aparezca tanto en
        # la hoja sscc_db como en el cruce (el groupby descarta claves
        # NaN). Cubre None y NaN por igual (fillna).
        df["nro_expte"] = df["nro_expte"].fillna(NRO_EXPTE_PLACEHOLDER)
        return df

    # --------------------------------------------------
    @staticmethod
    def _transform_nro_expte(x: Any) -> Any:
        """Convierte el expediente extraído al formato 900 + 5 dígitos + año."""
        if not isinstance(x, (str, bytes)) or x is None or x == "":
            return None

        expediente = x.split(" ")
        id_institucion = "900"
        nro_expediente = "00000"
        anio = "0000"
        if len(expediente) >= 2:
            anio = expediente[-1]
            anio = anio if len(anio) == 4 else "20" + anio
            nro_expediente = expediente[-2].zfill(5)
        return f"{id_institucion}{nro_expediente}{anio}"

    # --------------------------------------------------
    @staticmethod
    def _unir_nro_fondos(valores: pd.Series) -> Optional[str]:
        """Une los nro_fondo distintos de un expediente en un string.

        Un mismo expediente puede reunir más de un fondo (p.ej. dos
        anticipos rendidos juntos); se devuelven ordenados y separados
        por coma ("F1, F2"). Si la serie está vacía o toda nula,
        retorna ``None``.

        Args:
            valores: Serie con los ``nro_fondo`` de un grupo.

        Returns:
            Los fondos unidos por coma ordenados, o ``None``.
        """
        fondos = sorted({str(valor) for valor in valores if pd.notna(valor)})
        return ", ".join(fondos) if fondos else None

    # --------------------------------------------------
    async def compute_control_rendicion(
        self, params: ControlViaticosFilter
    ) -> List[dict]:
        """Cruce Anticipo/Rendición de Viáticos on-demand (sin persistir).

        Replica el cómputo del script original de invicofapy: rfondos04
        (PA3/REV) por ``nro_fondo``, gastos 372/373 por ``nro_expte`` y
        movimientos del banco (029/040/005) por ``nro_expte``, con las
        derivadas ``siif_saldo_anticipo``, ``siif_egreso_total`` y
        ``dif_egreso_total``. ``siif_rendicion`` y ``siif_reversion``
        se guardan con signo negativo (criterio de egreso), de modo que
        ``siif_saldo_anticipo`` = anticipo + reversión + rendición y
        ``siif_egreso_total`` = anticipo + reversión + reembolso (la
        misma suma que ``sscc_egreso_total`` del lado del banco).

        El ``nro_expte`` de cada comprobante de fondo se obtiene del
        gasto del mismo ``nro_fondo`` (372 o 373); los fondos sin
        contraparte en SIIF gastos (aún no rendidos) se incluyen en su
        propia fila con un nro_expte sintético único
        ("<nro_fondo> SIN RENDIR", p.ej. "1105 SIN RENDIR") y con su
        fondo en ``siif_nro_fondo``.

        El campo ``siif_nro_fondo`` (luego de ``nro_expte``) se deriva
        solo del SIIF: los gastos aportan el fondo de cada expediente
        y la fila placeholder conserva el de sus comprobantes; las
        filas que existen únicamente en el banco quedan en ``None``.

        Los lados vacíos se rellenan con columnas sintéticas para que
        los ``merge``/``groupby`` no truenen cuando todavía no hay
        datos crudos de un sistema (mismo criterio que
        ``compute_control_haberes``).

        Args:
            params: Filtro con el ``ejercicio`` a recalcular.

        Returns:
            Filas del cruce como lista de dicts (vacía si no hay datos).

        Raises:
            ValueError: Si falta el parámetro ``ejercicio``.
        """
        if params.ejercicio is None:
            raise ValueError("El parámetro 'ejercicio' es obligatorio.")

        ejercicio = params.ejercicio
        groupby_cols = ["ejercicio", "nro_expte"]

        # 🔹 SIIF rfondos04 (PA3/REV) agregado por nro_fondo
        siif_fondos = await self.generate_siif_fondo(ejercicio=ejercicio)
        if siif_fondos.empty:
            siif_fondos = pd.DataFrame(
                columns=["nro_fondo", "siif_anticipo", "siif_reversion"]
            )
        else:
            siif_fondos = siif_fondos.copy()
            siif_fondos["siif_anticipo"] = np.where(
                siif_fondos["tipo_comprobante"] == "PA3",
                siif_fondos["importe"],
                0,
            )
            siif_fondos["siif_reversion"] = np.where(
                siif_fondos["tipo_comprobante"] == "REV",
                siif_fondos["importe"],
                0,
            )
            siif_fondos = (
                siif_fondos.groupby(["nro_fondo"])[["siif_anticipo", "siif_reversion"]]
                .sum()
                .reset_index()
            )

        # 🔹 Banco INVICO (029/040/005) agregado por nro_expte
        sscc = await self.generate_banco(ejercicio=ejercicio)
        if sscc.empty:
            sscc = pd.DataFrame(
                columns=[
                    "nro_expte",
                    "sscc_anticipo",
                    "sscc_reversion",
                    "sscc_reembolso",
                    "sscc_egreso_total",
                ]
            )
        else:
            sscc = sscc.copy()
            # Movimientos sin expediente extraíble (concepto sin "EXP"
            # ni "EXPTE"): groupby descartaría las claves NaN, así que
            # se agrupan bajo un nro_expte placeholder para incluirlos
            # del cruce.
            sscc["nro_expte"] = sscc["nro_expte"].fillna(NRO_EXPTE_PLACEHOLDER)
            sscc["sscc_anticipo"] = np.where(
                sscc["cod_imputacion"] == "029", sscc["importe"], 0
            )
            sscc["sscc_reversion"] = np.where(
                sscc["cod_imputacion"] == "005", sscc["importe"], 0
            )
            sscc["sscc_reembolso"] = np.where(
                sscc["cod_imputacion"] == "040", sscc["importe"], 0
            )
            sscc = (
                sscc.groupby(["nro_expte"])[
                    ["sscc_anticipo", "sscc_reversion", "sscc_reembolso"]
                ]
                .sum()
                .reset_index()
            )
            sscc["sscc_egreso_total"] = (
                sscc.sscc_anticipo + sscc.sscc_reversion + sscc.sscc_reembolso
            )

        # 🔹 SIIF gastos (372 rendición / 373 reembolso)
        siif = await self.generate_siif_gastos(ejercicio=ejercicio)
        if siif.empty or "partida" not in siif.columns:
            siif = pd.DataFrame(
                columns=["ejercicio", "nro_expte", "nro_fondo", "partida", "importe"]
            )

        siif_rendicion = siif.loc[siif["partida"] == "372"]
        siif_rendicion = siif_rendicion.rename(columns={"importe": "siif_rendicion"})
        siif_rendicion = (
            siif_rendicion.groupby(groupby_cols)[["siif_rendicion"]].sum().reset_index()
        )

        # El nro_expte de cada comprobante de fondo (PA3/REV) sale de los
        # gastos del mismo nro_fondo (rendición 372 o reembolso 373). Un
        # fondo sin contraparte en SIIF gastos (aún no rendido) no tiene
        # expediente que heredar: en vez de perderlo o agruparlo en una
        # sola fila, se le asigna un nro_expte sintético único
        # "<nro_fondo> SIN RENDIR" (p.ej. "1105 SIN RENDIR") para que
        # cada fondo tenga su propia fila en el cruce y en el snapshot
        # (clave [ejercicio, nro_expte] de add_many).
        fondo_a_expte = (
            siif.dropna(subset=["nro_fondo", "nro_expte"])
            .drop_duplicates(subset=["nro_fondo"], keep="first")
            .set_index("nro_fondo")["nro_expte"]
        )
        # ``siif_nro_fondo`` por expediente: lo aportan los gastos SIIF
        # (372/373) y, en las filas sintéticas, el propio fondo. Las
        # filas que solo existen en el banco no matchean acá y quedan en
        # None (el campo viene del SIIF).
        expte_a_fondos = (
            siif.dropna(subset=["nro_expte", "nro_fondo"])
            .drop_duplicates(subset=["nro_expte", "nro_fondo"])
            .groupby("nro_expte")["nro_fondo"]
            .agg(self._unir_nro_fondos)
        )
        mapeo = siif_fondos["nro_fondo"].map(fondo_a_expte)
        sin_rendir = mapeo.isna()
        nro_expte_sin_rendir = (
            siif_fondos.loc[sin_rendir, "nro_fondo"].astype(str)
            + NRO_EXPTE_SIN_RENDIR_SUFFIX
        )
        # astype(object) antes del loc: si ningún fondo matchea, el map
        # devuelve float64 y asignarle strings tronaría (TypeError).
        siif_fondos["nro_expte"] = mapeo.astype(object)
        siif_fondos.loc[sin_rendir, "nro_expte"] = nro_expte_sin_rendir
        # Cada fila sintética conserva su fondo en siif_nro_fondo.
        expte_a_fondos = pd.concat(
            [
                expte_a_fondos,
                pd.Series(
                    siif_fondos.loc[sin_rendir, "nro_fondo"].astype(str).to_numpy(),
                    index=nro_expte_sin_rendir.to_numpy(),
                ),
            ]
        )
        siif_fondos["ejercicio"] = ejercicio
        siif_fondos = (
            siif_fondos.groupby(groupby_cols)[["siif_anticipo", "siif_reversion"]]
            .sum()
            .reset_index()
        )

        # Outer join por nro_expte: la rendición sin comprobante de
        # fondo y el comprobante de fondo aún no rendido conviven en el
        # cruce (los lados faltantes quedan en NaN y se normalizan más
        # abajo con fillna antes del groupby final). Las claves se
        # normalizan porque con lados vacíos pandas deja columnas en
        # dtype object/float64 y el merge outer truena.
        siif_rendicion["ejercicio"] = siif_rendicion["ejercicio"].astype("int64")
        siif_fondos["ejercicio"] = siif_fondos["ejercicio"].astype("int64")
        siif_rendicion["nro_expte"] = siif_rendicion["nro_expte"].astype(object)
        siif_fondos["nro_expte"] = siif_fondos["nro_expte"].astype(object)
        df = siif_rendicion.merge(siif_fondos, how="outer", on=groupby_cols)

        siif_reembolso = siif.loc[siif["partida"] == "373"]
        siif_reembolso = siif_reembolso.rename(columns={"importe": "siif_reembolso"})
        siif_reembolso = (
            siif_reembolso.groupby(["nro_expte"])[["siif_reembolso"]]
            .sum()
            .reset_index()
        )
        # Outer join también con reembolsos (373): un nro_expte con
        # reembolso pero sin rendición 372 no debe perder el importe
        # de siif_reembolso (y quedar en 0 erróneamente).
        df = df.merge(siif_reembolso, how="outer", on="nro_expte")

        # Outer join con el banco: incluye los nro_expte que solo
        # aparecen en sscc (sin rendición 372 en SIIF). En esas filas
        # las columnas siif_ quedan en NaN y el groupby posterior las
        # convierte en 0 (mismo criterio inverso que sscc_* cuando no
        # hay datos de banco).
        df = df.merge(sscc, how="outer", on="nro_expte")
        # El lado izquierdo (siif) aporta 'ejercicio': al venir solo de
        # sscc la columna llega en NaN, así que se rellena con el
        # parámetro y se restaura a int (el merge con NaN la promueve a
        # float y el reporte espera un entero).
        df["ejercicio"] = df["ejercicio"].fillna(ejercicio)
        if pd.api.types.is_float_dtype(df["ejercicio"]):
            df["ejercicio"] = df["ejercicio"].astype(int)

        # Normaliza los importes: las filas que vienen de un solo lado
        # (siif o sscc) traen NaN en las columnas del otro; se convierten
        # en 0.0 y se fuerzan a float para que el groupby no dependa del
        # dtype object que produce el merge con un DataFrame vacío.
        metric_cols = [
            "siif_anticipo",
            "siif_rendicion",
            "siif_reversion",
            "siif_reembolso",
            "sscc_anticipo",
            "sscc_reversion",
            "sscc_reembolso",
            "sscc_egreso_total",
        ]
        df[metric_cols] = df[metric_cols].fillna(0.0).astype(float)

        df = (
            df.groupby(groupby_cols)[
                [
                    "siif_anticipo",
                    "siif_rendicion",
                    "siif_reversion",
                    "siif_reembolso",
                    "sscc_anticipo",
                    "sscc_reversion",
                    "sscc_reembolso",
                    "sscc_egreso_total",
                ]
            ]
            .sum()
            .reset_index()
        )
        # ``siif_nro_fondo`` se inserta junto a ``nro_expte`` (mismo
        # orden que el reporte): es constante por expediente, así que
        # se calcula después del groupby final. Las filas solo
        # presentes en el banco quedan en None (el campo viene del
        # SIIF); las filas sintéticas "<fondo> SIN RENDIR" traen su
        # propio fondo (expte_a_fondos las incluye). El astype(object)
        # evita que un mapa vacío produzca float64, y el where final
        # garantiza None explícito en la fuente (nunca NaN), sin
        # depender del saneador final ni de la serialización de la ruta.
        siif_nro_fondo = df["nro_expte"].map(expte_a_fondos).astype(object)
        siif_nro_fondo = siif_nro_fondo.where(pd.notna(siif_nro_fondo), None)
        df.insert(2, "siif_nro_fondo", siif_nro_fondo)
        # Signos SIIF: la rendición (372) y la reversión (REV) se
        # guardan en negativo (criterio de egreso), de modo que saldo y
        # egreso total son sumas directas. Se resta en vez de multiplicar
        # por -1 para no dejar -0.0 en las filas sin importe.
        df["siif_rendicion"] = 0.0 - df["siif_rendicion"]
        df["siif_reversion"] = 0.0 - df["siif_reversion"]
        df["siif_saldo_anticipo"] = (
            df.siif_anticipo + df.siif_reversion + df.siif_rendicion
        )
        df["siif_egreso_total"] = (
            df.siif_anticipo + df.siif_reversion + df.siif_reembolso
        )
        df["dif_egreso_total"] = df["siif_egreso_total"] - df["sscc_egreso_total"]

        if df.empty:
            return []

        df = sanitize_dataframe_for_json_with_datetime(df)
        return df.replace({np.nan: None}).to_dict(orient="records")

    # -------------------------------------------------
    async def export(self, params: ControlViaticosLiteFilter) -> dict[str, Any]:
        """Encola la exportación a Google Sheets y responde de inmediato.

        Sube las hojas ``control_rendicion_db`` (snapshot con
        fallback on-demand), ``siif_fondos_db``,
        ``siif_gastos_db`` y ``sscc_db``. NO se genera el archivo
        Excel (patrón ``control_banco`` / ``control_honorarios``): el
        trabajo pesado corre como tarea de fondo para no bloquear el
        event loop ni agotar el timeout de Koyeb.

        Se encola con ``asyncio.create_task`` (y no con
        ``BackgroundTasks``) para ser compatible con la ruta ``/export``
        del ``GenericRouterFactory``, que no inyecta ``BackgroundTasks``.
        """
        if params.ejercicio is None:
            raise HTTPException(
                status_code=400,
                detail="El parámetro 'ejercicio' es obligatorio para exportar.",
            )
        asyncio.create_task(self._export_to_google_sheets(params))
        return {
            "title": "Exportación a Google Sheets iniciada",
            "detail": (
                "El Google Sheet se actualizará en segundo plano con las hojas: "
                "control_rendicion_db, siif_fondos_db, siif_gastos_db y sscc_db."
            ),
            "spreadsheet_key": SPREADSHEET_KEY_CONTROL_VIATICOS,
        }

    # -------------------------------------------------
    async def _export_to_google_sheets(self, params: ControlViaticosLiteFilter) -> None:
        """Tarea de fondo: sube cada hoja a Google Sheets, una por vez.

        En background no hay respuesta HTTP que retornar: los errores se
        loguean para que sean visibles en los logs de Koyeb.
        """
        search_params = ControlViaticosFilter(ejercicio=params.ejercicio, limit=None)
        async with _export_lock:
            # 1. Snapshot del cruce (fallback a cómputo on-demand)
            snapshot = await self.get_all(params=search_params)
            control_rendicion = (
                pd.DataFrame([doc.model_dump(by_alias=True) for doc in snapshot])
                if snapshot
                else pd.DataFrame(
                    await self.compute_control_rendicion(params=search_params)
                )
            )
            # Mismo criterio de orden que la grilla del frontend
            # (``_ordenar_control_viaticos``): primero las filas con
            # diferencia de egreso total (por valor absoluto descendente)
            # y, en segundo lugar, por nro_expte de menor a mayor.
            control_rendicion = self._ordenar_para_exportacion(control_rendicion)

            # 2. Hojas SIIF crudas del mismo ejercicio
            siif_fondos = await self.generate_siif_fondo(ejercicio=params.ejercicio)
            siif_gastos = await self.generate_siif_gastos(ejercicio=params.ejercicio)
            sscc = await self.generate_banco(ejercicio=params.ejercicio)

            # 3. Upload hoja por hoja (fuera del event loop)
            sheets: list[tuple[pd.DataFrame, str]] = [
                (control_rendicion, "control_rendicion_db"),
                (siif_fondos, "siif_fondos_db"),
                (siif_gastos, "siif_gastos_db"),
                (sscc, "sscc_db"),
            ]
            for df, sheet_name in sheets:
                try:
                    await run_in_threadpool(self._build_df_and_upload, df, sheet_name)
                    logger.info(
                        f"Control Viáticos: hoja '{sheet_name}' "
                        "actualizada en Google Sheets"
                    )
                except Exception as e:
                    logger.error(
                        f"Control Viáticos: error al subir la hoja '{sheet_name}': {e}"
                    )
        logger.info("Control Viáticos: exportación a Google Sheets finalizada")

    # -------------------------------------------------
    @staticmethod
    def _ordenar_para_exportacion(df: pd.DataFrame) -> pd.DataFrame:
        """Ordena la hoja ``control_rendicion_db`` como la grilla del front.

        Criterio (idéntico a ``_ordenar_control_viaticos`` de
        ``invico_streamlit``):

        1. Primero las filas con ``dif_egreso_total`` distinto de cero
           (tolerancia de un centavo), ordenadas por el valor ABSOLUTO
           de la diferencia en orden descendente: así diferencias de
           igual magnitud y signo opuesto (p.ej. -5500 y 5500) quedan
           contiguas.
        2. Después las filas sin diferencia (dif = 0 o nula).

        En ambos grupos el empate se resuelve por ``nro_expte`` de menor
        a mayor. El orden es estable (``kind="stable"``), de modo que
        filas con igual clave conservan el orden previo del snapshot.

        No muta el DataFrame recibido: trabaja sobre una copia local y
        descarta las columnas auxiliares antes de devolverla.

        Args:
            df: DataFrame del cruce (puede venir vacío).

        Returns:
            DataFrame ordenado (o el original sin cambios si está vacío
            o no contiene la columna ``dif_egreso_total``).
        """
        if df.empty or "dif_egreso_total" not in df.columns:
            return df

        ordenado = df.copy()
        abs_dif: pd.Series = (
            pd.to_numeric(ordenado["dif_egreso_total"], errors="coerce")
            .fillna(0.0)
            .abs()
        )
        ordenado["_abs_dif"] = abs_dif
        # Tolerancia 0.01 (centavo): diferencia real de egreso total.
        ordenado["_tiene_dif"] = (abs_dif > 0.01).astype("int8")

        by: list[str] = ["_tiene_dif", "_abs_dif"]
        ascending: list[bool] = [False, False]
        if "nro_expte" in ordenado.columns:
            by.append("nro_expte")
            ascending.append(True)

        ordenado = ordenado.sort_values(
            by=by,
            ascending=ascending,
            na_position="last",
            kind="stable",
        )
        return ordenado.drop(columns=["_abs_dif", "_tiene_dif"])

    # -------------------------------------------------
    @staticmethod
    def _build_df_and_upload(df: pd.DataFrame, sheet_name: str) -> None:
        """Descarta los id internos y sube la hoja (bloqueante → threadpool).

        NO genera el archivo Excel: solo sube la hoja a Google Sheets.

        Sanitiza explícitamente (defensa en profundidad) para que ninguna
        celda viaje como ``nan``: gspread serializa con
        ``json.dumps(allow_nan=False)`` y una sola celda NaN aborta la
        subida completa con 'Out of range float values are not JSON
        compliant: nan' (hoja vacía en Google Sheets).
        """
        df = df.drop(columns=["id", "_id"], errors="ignore")
        df = sanitize_dataframe_for_json_with_datetime(df)
        upload_multiple_dataframes_to_google_sheets(
            [(df, sheet_name)],
            spreadsheet_key=SPREADSHEET_KEY_CONTROL_VIATICOS,
        )


ControlViaticosServiceDependency = Annotated[ControlViaticosService, Depends()]
