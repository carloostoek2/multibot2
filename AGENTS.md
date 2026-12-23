# AGENTS.md — multibot2

Guía del repo: `CLAUDE.md` (arquitectura, entorno, operación) y
[`docs/CONTENEDORES.md`](docs/CONTENEDORES.md). Reglas de infraestructura:
`/home/ubuntu/stacks/AGENTS.md`.

## Flujo de ramas (obligatorio)

Doc completo: `/home/ubuntu/stacks/FLUJO_RAMAS.md`.

- `dev` es la rama de integración. Cada cambio va en su propia rama desde `dev`
  (`feat/…`, `fix/…`, `docs/…`, `chore/…`, `refactor/…`), commit convencional,
  push de ESA rama y PR contra `dev` (squash merge).
- Prohibido pushear directo a `dev` o a `main`: GitHub lo rechaza (rama protegida)
  y el hook local `pre-push` lo bloquea. No trabajes en `main`.
- `main` es producción: solo entra por PR `dev` → `main` (release, merge commit);
  ese merge dispara el auto-deploy. Hotfix: rama desde `main`, PR a `main`, y
  back-merge a `dev`.
- Antes de mergear un PR: revisión registrada en el PR con veredicto y tests en
  verde. Herramientas: `scripts/nueva-rama.sh`, `scripts/cerrar-pr.sh` en
  `/home/ubuntu/stacks/scripts/`.
