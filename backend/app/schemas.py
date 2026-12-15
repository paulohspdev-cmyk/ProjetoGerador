from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)
    otp: str | None = Field(default=None, min_length=6, max_length=8)


class CustomerLogin(BaseModel):
    tag: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=256)
    otp: str | None = Field(default=None, min_length=6, max_length=8)


class UserCreate(BaseModel):
    rentals: dict[str, str] = Field(default_factory=dict)
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(default="", max_length=254)
    password: str = Field(min_length=8, max_length=256)
    role: str = Field(default="visualizacao")


class UserUpdate(BaseModel):
    rentals: dict[str, str] | None = None
    name: str | None = Field(default=None, min_length=2, max_length=120)
    password: str | None = Field(default=None, min_length=8, max_length=256)
    role: str | None = None
    active: bool | None = None


# RCG-09 CR-01: rapid_device_num é o número que o provisionamento aloca no Rapid e, no backend,
# também a marca de "provisionado". Gravado pelo cadastro sem binding, travava provision,
# reconfigure e retire com 409 (estado do G-169). O cadastro não informa o número: recusa explícita.
_COMAP_MARKERS = (
    "comap",
    "inteligen",
    "intelisys",
    "inteli compact",
    "inteli lite",
    "inteli drive",
    "inteli mains",
    "inteli vision",
)

# RCG-09 CR-04: o gate de comando IG4 (ig4_prod/ig4_lab.is_target) exige controller_type COMAP.
# Reclassificar estes modelos habilitaria START/STOP de IG4 cadastrado pelo formulário quando
# allowlistado, e comando sem homologação é proibido. DECISÃO M01 (RCG-09): manter esta exceção
# e não desacoplar o gate. PENDÊNCIA DO DIRETOR: homologação de comando IG4 em campo. Só depois
# dela a exceção pode sair. tests/rcg09_cr04_controller_type.py (seção 3) trava a exceção.
_COMMAND_GATED_BY_CONTROLLER_TYPE = {"ig4 200", "ig4-200", "inteligen4 200", "inteligen 4 200"}


def legacy_controller_type(controller: str) -> str:
    """Classificação anterior à RCG-09 (marcadores de texto), mantida para comparação e IG4."""
    text = " ".join(controller.strip().lower().replace("-", " ").split())
    if any(marker in text for marker in _COMAP_MARKERS):
        return "COMAP"
    if text.startswith("dse") or text.startswith("deep sea") or "deep sea electronics" in text:
        return "DSE"
    return "GENERIC"


def classify_controller_type(controller: str) -> str:
    """RCG-09 CR-04: família pelo fabricante do Controller Pack ou do catálogo.

    Os marcadores de texto não reconheciam "InteliCompact NT", "IG-NT" e "InteliLite 4 AMF 25"
    (GENERIC), o que desligava sentinelas ComAp, ambiguidade de barramento e identidade ComAp.
    Modelo sem pack/catálogo e modelos com gate de comando por controller_type: regra anterior.
    """
    from .controller_library import catalog_for_model, pack_for_model

    legacy = legacy_controller_type(controller)
    model = " ".join(controller.strip().casefold().split())
    if model.startswith("comap "):
        model = model[6:].strip()
    if model in _COMMAND_GATED_BY_CONTROLLER_TYPE:
        return legacy
    source = pack_for_model(controller) or catalog_for_model(controller) or {}
    manufacturer = str(source.get("manufacturer") or "").strip().casefold()
    if manufacturer == "comap":
        return "COMAP"
    if manufacturer in {"dse", "deep sea electronics"}:
        return "DSE"
    return legacy


RAPID_DEVICE_BY_PROVISIONING = (
    "O identificador de telemetria (Rapid Device) é alocado pelo provisionamento; "
    "não informe no cadastro"
)


def _reject_rapid_device_num(value: int | None) -> None:
    if value is not None:
        raise ValueError(RAPID_DEVICE_BY_PROVISIONING)


class GeneratorCreate(BaseModel):
    tag: str = Field(min_length=1, max_length=32)
    name: str | None = Field(default=None, max_length=160)
    customer: str | None = Field(default=None, max_length=160)
    site: str = Field(min_length=1, max_length=160)
    controller: str = Field(min_length=1, max_length=160)
    controllerType: str | None = None
    modemId: str | None = Field(default=None, max_length=80)
    transport: str = "reverse_tcp"
    ip: str | None = None
    listenPort: int = Field(default=0, ge=0, le=65535)
    modbusUnit: int = Field(default=1, ge=1, le=247)
    rapidDeviceNum: int | None = Field(default=None, ge=1)
    nominalPower: float | None = Field(default=None, gt=0, le=100000)
    fuelCapacityLiters: float | None = Field(default=None, gt=0, le=100000)
    powerTopology: Literal["auto", "mains_genset", "genset_only"] = "auto"
    enabled: bool = True

    @field_validator("rapidDeviceNum")
    @classmethod
    def reject_rapid_device_on_create(cls, value: int | None) -> int | None:
        _reject_rapid_device_num(value)
        return value

    @field_validator("tag", "site", "controller")
    @classmethod
    def require_nonblank_generator_field(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Campo obrigatório do gerador não pode conter apenas espaços")
        return cleaned

    @field_validator("name")
    @classmethod
    def require_nonblank_generator_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Nome do gerador não pode conter apenas espaços")
        return cleaned

    @model_validator(mode="after")
    def normalize_controller(self):
        if self.transport not in {"reverse_tcp", "modbus_tcp_direct", "rtu_over_tcp", "modbus_rtu_serial"}:
            raise ValueError("Transporte inválido")
        if self.transport in {"modbus_tcp_direct", "rtu_over_tcp"} and self.listenPort == 0:
            self.listenPort = 502
        if self.transport == "reverse_tcp" and self.listenPort == 0:
            raise ValueError("Transporte TCP exige porta válida entre 1 e 65535")
        if self.transport in {"modbus_tcp_direct", "rtu_over_tcp"} and not str(self.ip or "").strip():
            raise ValueError("Transporte TCP direto exige host/IP")
        if self.transport == "modbus_rtu_serial" and not str(self.ip or "").strip():
            raise ValueError("Transporte serial exige dispositivo, por exemplo /dev/ttyUSB0")
        if not self.controllerType:
            self.controllerType = classify_controller_type(self.controller)
        else:
            self.controllerType = self.controllerType.strip().upper()
        return self

    def to_db(self):
        model = self.controller.strip()
        if self.controllerType == "COMAP" and model.lower().startswith("comap "):
            model = model[6:].strip()
        if self.controllerType == "DSE" and model.lower().startswith("deep sea "):
            model = model[9:].strip()
        return {
            "tag": self.tag,
            "name": self.name or self.tag,
            "customer": self.customer or "",
            "site": self.site,
            "controller_type": self.controllerType,
            "controller_model": model,
            "transport": self.transport,
            "host": self.ip or "",
            "listen_port": self.listenPort,
            "modbus_unit": self.modbusUnit,
            "rapid_device_num": self.rapidDeviceNum,
            "nominal_power_kw": self.nominalPower,
            "fuel_capacity_l": self.fuelCapacityLiters,
            "power_topology": self.powerTopology,
            "enabled": self.enabled,
        }


class GeneratorUpdate(BaseModel):
    tag: str | None = Field(default=None, min_length=1, max_length=32)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    customer: str | None = Field(default=None, max_length=160)
    site: str | None = Field(default=None, min_length=1, max_length=160)
    modemId: str | None = Field(default=None, max_length=80)
    transport: str | None = None
    ip: str | None = None
    listenPort: int | None = Field(default=None, ge=1, le=65535)
    modbusUnit: int | None = Field(default=None, ge=1, le=247)
    rapidDeviceNum: int | None = Field(default=None, ge=1)
    nominalPower: float | None = Field(default=None, gt=0, le=100000)
    fuelCapacityLiters: float | None = Field(default=None, gt=0, le=100000)
    powerTopology: Literal["auto", "mains_genset", "genset_only"] | None = None
    enabled: bool | None = None

    @field_validator("rapidDeviceNum")
    @classmethod
    def reject_rapid_device_on_update(cls, value: int | None) -> int | None:
        _reject_rapid_device_num(value)
        return value

    @field_validator("tag", "name", "site")
    @classmethod
    def require_nonblank_generator_update(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Campo obrigatório do gerador não pode conter apenas espaços")
        return cleaned

    @model_validator(mode="after")
    def validate_transport(self):
        if self.transport is not None and self.transport not in {"reverse_tcp", "modbus_tcp_direct", "rtu_over_tcp", "modbus_rtu_serial"}:
            raise ValueError("Transporte inválido")
        if self.transport in {"modbus_tcp_direct", "rtu_over_tcp", "modbus_rtu_serial"} and self.ip is not None and not self.ip.strip():
            raise ValueError("Host/dispositivo não pode ficar vazio para este transporte")
        return self

    def to_db(self):
        mapping = {
            "tag": self.tag,
            "name": self.name,
            "customer": self.customer,
            "site": self.site,
            "transport": self.transport,
            "host": self.ip,
            "listen_port": self.listenPort,
            "modbus_unit": self.modbusUnit,
            "rapid_device_num": self.rapidDeviceNum,
            "nominal_power_kw": self.nominalPower,
            "fuel_capacity_l": self.fuelCapacityLiters,
            "power_topology": self.powerTopology,
            "enabled": self.enabled,
        }
        result = {key: value for key, value in mapping.items() if value is not None}
        if "nominalPower" in self.model_fields_set:
            result["nominal_power_kw"] = self.nominalPower
        if "fuelCapacityLiters" in self.model_fields_set:
            result["fuel_capacity_l"] = self.fuelCapacityLiters
        return result


class CommandRequest(BaseModel):
    confirmation: str = Field(min_length=1, max_length=16)
