"""
donchian-ensemble-v3: la v2 con la banda del stop RECALIBRADA para velas de 4h.

Por que una v3 y no un cambio en la v2: `donchian-ensemble-v2` ya esta pre-registrada en `lab/exits.py`, y la
regla del proyecto es versionar antes de ver resultados (CLAUDE.md, "Anti-p-hacking"). Cambiarla en el lugar
borraria la unica forma de comparar las dos calibraciones. La v2 queda congelada; esta hereda TODO menos la
banda de entrada.

QUE CAMBIA (medido el 2026-12-30 sobre 439 dias y 7 simbolos, 4,4 M de velas de 1m propias):

La banda [8 %, 20 %] de la v2 se eligio el 2026-10-26 sin medir, y resulta estar bien calibrada para velas
DIARIAS: en 1D la distancia cruda 3*ATR(14)/precio tiene p10 = 10,37 % y p90 = 21,90 %, casi esa banda. Pero
este bot corre en 4h, donde esa distancia tiene p50 = 5,25 % y p90 = 8,36 %. El piso de 8 % queda por ENCIMA
del percentil 75 (6,70 %): en mas del 80 % de las operaciones el ATR se descartaba y quedaba un stop plano de
8 %. Se vio en vivo: las 4 posiciones abiertas el 2026-12-30 tenian las CUATRO el tag `dch:800`.

Y el dano no era solo un stop ancho. Con f = 8 % y RR = 2 el objetivo queda a +16 %, lejisimos para una vela de
4h con volatilidad tipica de 1,75 %, mientras que el -8 % se toca facil. Esa asimetria perdedora no venia de la
estrategia sino de la calibracion, y es candidata a explicar parte del "30 cerradas, 30 perdedoras" de la v1.

Banda nueva = (p10, p90) medidos en 4h. El piso por costo (5 x 14 bps = 0,70 %) no manda aca: manda el p10.

Todo lo demas se hereda sin tocar: las senales de la v1, la relacion 1:2, el f congelado en el `enter_tag`, el
stop y el objetivo puestos como ordenes en Bybit (`POST /v5/position/trading-stop`) con su revalidacion, y la
salida SOLO por stop u objetivo.

Las operaciones ya abiertas no se tocan: su f viaja en el tag y `decode_tag` valida contra TAG_MIN/TAG_MAX (el
rango de sanidad de la familia), no contra la banda de entrada, justamente para que recalibrar no deje
huerfana a ninguna. La banda nueva rige para las entradas NUEVAS.
"""

from __future__ import annotations

from DonchianEnsembleV2 import DonchianEnsembleV2

# Copia literal de BANDA_MEDIDA["4h"] de heatsignal/lab/sltp.py (el venv de Freqtrade no tiene heatsignal).
# Un test compara los dos lados y falla si se separan.
SL_MIN_4H = 0.03603   # p10 medido en 4h
SL_MAX_4H = 0.08355   # p90 medido en 4h


class DonchianEnsembleV3(DonchianEnsembleV2):
    INTERFACE_VERSION = 3

    SL_LO = SL_MIN_4H
    SL_HI = SL_MAX_4H

    # Piso de seguridad: el f mas ancho que ESTA version puede poner. Literal y no -SL_MAX_4H porque el panel
    # lo lee con ast.literal_eval, que no entiende una operacion unaria; un test ata los dos valores.
    # custom_stoploss lo aprieta al f real de cada operacion, asi que esto solo actua si todo lo demas falla.
    stoploss = -0.08355
