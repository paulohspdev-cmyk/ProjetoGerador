"""RCG-07 Setor 4 (5) / N02 (H12): pack_for_model em cache.

Achado N02 (FAB-0085): 3,06 ms por pack_for_model (inventário rglob + stat refeito a cada
chamada); >= 2 chamadas por gerador a cada passada -> ~3 s de loop a cada 5 s com 500 geradores.
Aqui: (1) resultado idêntico à busca linear antiga para todo modelo/alias; (2) 1000 consultas
(500 geradores x 2) fazem no máximo 1 varredura e custam uma fração do tempo antigo;
(3) mudança de manifesto em disco é detectada após o TTL; invalidate força nova varredura.
"""

import os
import time

os.environ["RC_PACK_INVENTORY_TTL"] = "5"

from app import controller_library as cl  # noqa: E402


def linear(model):
    wanted = cl._norm(model)
    if not wanted:
        return None
    for pack in cl.list_controller_packs():
        if any(cl._norm(n) == wanted for n in [pack.get("model"), *(pack.get("aliases") or [])]):
            return pack
    return None


packs = cl.list_controller_packs()
names = sorted({n for p in packs for n in [p.get("model"), *(p.get("aliases") or [])] if n})
assert names, "nenhum pack no repositório"
for name in names + ["inexistente-xyz", "", None]:
    assert cl.pack_for_model(name) is linear(name), name
    if name:
        assert cl.pack_for_model(name.upper()) is linear(name), name
print(f"Resultado idêntico à busca linear para {len(names)} modelos/aliases (+ maiúsculas e ausentes): OK")

# Custo antigo de referência: varredura completa por chamada.
started = time.perf_counter()
for _ in range(20):
    cl._controller_pack_inventory()
scan_ms = (time.perf_counter() - started) * 1000 / 20

cl.invalidate_controller_packs_cache()
cl.list_controller_packs()
scans_before = cl.pack_cache_stats["inventoryScans"]
started = time.perf_counter()
for i in range(1000):
    cl.pack_for_model(names[i % len(names)])
total_ms = (time.perf_counter() - started) * 1000
scans = cl.pack_cache_stats["inventoryScans"] - scans_before
assert scans == 0, scans
assert total_ms < max(50.0, scan_ms * 1000 / 20), (total_ms, scan_ms)
print(f"1000 consultas (500 geradores x 2): {total_ms:.1f} ms, {scans} varreduras "
      f"(antes: ~{scan_ms:.2f} ms por consulta = ~{scan_ms * 1000:.0f} ms): OK")

# Mudança de manifesto detectada após o TTL; invalidate força varredura imediata.
real_inventory = cl._controller_pack_inventory
bump = {"on": False}


def changed_inventory():
    items = real_inventory()
    if bump["on"]:
        lifecycle, path, mtime, size = items[0]
        items[0] = (lifecycle, path, mtime + 1, size)
    return items


cl._controller_pack_inventory = changed_inventory
cl.PACK_INVENTORY_TTL = 0.2
cl.invalidate_controller_packs_cache()
cl.list_controller_packs()
rebuilds = cl.pack_cache_stats["rebuilds"]
bump["on"] = True
cl.pack_for_model(names[0])
assert cl.pack_cache_stats["rebuilds"] == rebuilds, "dentro do TTL não revarre"
time.sleep(0.25)
cl.pack_for_model(names[0])
assert cl.pack_cache_stats["rebuilds"] == rebuilds + 1, "após o TTL a mudança é detectada"
bump["on"] = False
cl.invalidate_controller_packs_cache()
cl.pack_for_model(names[0])
assert cl.pack_cache_stats["rebuilds"] == rebuilds + 2, "invalidate força nova varredura"
cl._controller_pack_inventory = real_inventory
print("Manifesto alterado: detectado após o TTL (não antes); invalidate força varredura: OK")
print("RC Geradores pack_for_model em cache (RCG-07 Setor 4.5 / N02): OK")
