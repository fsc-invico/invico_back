__all__ = [
    "ControlViaticosRendicionReport",
    "ControlViaticosRendicionDocument",
    "ControlViaticosFilter",
    "ControlViaticosLiteFilter",
    "ControlViaticosGenerateFilter",
]


from typing import Optional

from pydantic import AliasChoices, BaseModel, Field
from pydantic_mongo import PydanticObjectId

from ...utils import BaseFilterParams, CamelModel


# -------------------------------------------------
class ControlViaticosRendicionReport(BaseModel):
    ejercicio: int
    # mes: str
    nro_expte: str
    # nro_fondo del SIIF (rfondos04/gastos) del expediente; None cuando
    # la fila existe solo en el banco (sscc), ya que el campo viene del
    # SIIF.
    siif_nro_fondo: Optional[str] = None
    siif_anticipo: float
    siif_rendicion: float
    siif_reversion: float
    siif_saldo_anticipo: float  # anticipo + reversión + rendición (firmados)
    siif_reembolso: float
    # Egresos SIIF = anticipo + reversión + reembolso (reversión y
    # rendición en signo negativo). Los AliasChoices permiten leer
    # snapshots persistidos con los nombres antiguos (*_gasto_total).
    siif_egreso_total: float = Field(
        validation_alias=AliasChoices("siif_egreso_total", "siif_gasto_total")
    )
    sscc_anticipo: float
    sscc_reversion: float
    sscc_reembolso: float
    # Egresos SSCC = anticipo + reversión + reembolso (mismo criterio
    # que siif_egreso_total, para que la diferencia sea comparable).
    sscc_egreso_total: float = Field(
        validation_alias=AliasChoices("sscc_egreso_total", "sscc_gasto_total")
    )
    dif_egreso_total: float = Field(
        validation_alias=AliasChoices("dif_egreso_total", "dif_gasto_total")
    )


# -------------------------------------------------
class ControlViaticosRendicionDocument(ControlViaticosRendicionReport):
    id: PydanticObjectId = Field(validation_alias=AliasChoices("_id", "id"))


# -------------------------------------------------
class ControlViaticosFilter(BaseFilterParams):
    ejercicio: Optional[int] = None
    fuente: Optional[int] = None


# Este se usa para el Excel y Borrar (Sin limit/offset)
# -------------------------------------------------
class ControlViaticosLiteFilter(CamelModel):
    query_filter: str = ""
    ejercicio: Optional[int] = None


# Filtro del endpoint /generate: el backend arma el cruce on-demand
# -------------------------------------------------
class ControlViaticosGenerateFilter(CamelModel):
    ejercicio: int
