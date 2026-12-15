from fastapi import FastAPI, HTTPException, Response, Depends
import os
import requests
import json
from app.netbox_client import id_cluster_docker_local, creer_vm, trouver_vm, changer_statut_vm, supprimer_vm
from typing import Literal
from pydantic import BaseModel, Field
from app.securite import exiger_lecture, exiger_admin, WEBHOOK_SECRET
from fastapi import FastAPI, HTTPException, Response, Depends, Header
from fastapi.responses import PlainTextResponse

DOCKER = os.environ.get("DOCKER_API_URL", "http://127.0.0.1:2375")

app = FastAPI()

remediations = 0  # counter en mémoire : repart de zéro au redémarrage, et c'est normal


Image = Literal["nginx:alpine", "redis:alpine", "httpd:alpine"]


class ConteneurACreer(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,30}$")
    image: Image

class Alerte(BaseModel):
    alert: Literal["container_down"]
    container: str = Field(pattern=r"^[a-z][a-z0-9-]{1,30}$")


ERREUR_401 = {401: {"description": "Token absent ou inconnu"}}
ERREUR_403 = {403: {"description": "Token valide mais rôle insuffisant"}}
ERREUR_404 = {404: {"description": "Conteneur inconnu ou non géré par l'API"}}
ERREUR_409 = {409: {"description": "Conflit avec l'état actuel du conteneur"}}


def get_managed_container(id: str) -> dict:
    response = requests.get(DOCKER + f"/containers/{id}/json", timeout=5)
    if response.status_code == 404:
        raise HTTPException(status_code=404)
    response.raise_for_status()
    data = response.json()

    labels = data["Config"]["Labels"] or {}
    if labels.get("adminapi.managed") != "true":
        raise HTTPException(status_code=404)

    return data

@app.get("/health", summary="Vérifie que l'API répond")
async def root():
    return {"status": "ok"}

@app.get(
    "/containers",
    summary="Liste les conteneurs gérés par l'API",
    responses=ERREUR_401,
)
async def getContainers(role: str = Depends(exiger_lecture)):
    response = requests.get(DOCKER + "/containers/json", params={
    "all": "true",
    "filters": '{"label":["adminapi.managed=true"]}'
}, timeout=5)
    response.raise_for_status()
    response = response.json()

    result = []
    for r in response:
        conteneur = {"id": r["Id"], "name": r["Names"][0].lstrip("/"), "image": r["Image"], "state": r["State"]}
        result.append(conteneur)
    return result

@app.get(
    "/containers/{id}",
    summary="Donne les détails d'un conteneur géré",
    responses=ERREUR_401 | ERREUR_404,
)
async def getContainer(id: str, role: str = Depends(exiger_lecture)):
    response = requests.get(DOCKER + f"/containers/{id}/json", timeout=5)
    if response.status_code == 404:
        raise HTTPException(status_code=404)
    response.raise_for_status()
    data = response.json()

    labels = data["Config"]["Labels"] or {}
    if labels.get("adminapi.managed") != "true":
        raise HTTPException(status_code=404)

    return {
        "id": data["Id"],
        "name": data["Name"].lstrip("/"),
        "image": data["Config"]["Image"],
        "state": data["State"]["Status"],
    }

@app.post(
    "/containers",
    status_code=201,
    summary="Crée et démarre un nouveau conteneur",
    responses=ERREUR_401 | ERREUR_403 | ERREUR_409,
)
async def creerConteneur(demande: ConteneurACreer, role: str = Depends(exiger_admin)):
    corps = {"Image": demande.image, "Labels": {"adminapi.managed": "true"}}
    response = requests.post(
        DOCKER + "/containers/create",
        params={"name": demande.name},
        json=corps,
        timeout=10,
    )
    if response.status_code == 409:
        raise HTTPException(status_code=409)
    response.raise_for_status()
    id = response.json()["Id"]

    requests.post(DOCKER + f"/containers/{id}/start", timeout=10).raise_for_status()

    data = requests.get(DOCKER + f"/containers/{id}/json", timeout=5).json()
    creer_vm(data["Name"].lstrip("/"), id_cluster_docker_local())
    return {
        "id": data["Id"],
        "name": data["Name"].lstrip("/"),
        "image": data["Config"]["Image"],
        "state": data["State"]["Status"],
    }

@app.post(
    "/containers/{id}/stop",
    summary="Arrête un conteneur géré",
    responses=ERREUR_401 | ERREUR_403 | ERREUR_404 | ERREUR_409,
)
async def arreterConteneur(id: str, role: str = Depends(exiger_admin)):
    conteneur = get_managed_container(id)
    response = requests.post(DOCKER + f"/containers/{id}/stop", params={"t": 2}, timeout=30)
    if response.status_code == 304:
        raise HTTPException(status_code=409)
    response.raise_for_status()

    data = requests.get(DOCKER + f"/containers/{id}/json", timeout=5).json()
    vm = trouver_vm(conteneur["Name"].lstrip("/"), id_cluster_docker_local())
    if vm:
      changer_statut_vm(vm["id"], "offline")
    return {
        "id": data["Id"],
        "name": data["Name"].lstrip("/"),
        "image": data["Config"]["Image"],
        "state": data["State"]["Status"],
    }


@app.post(
    "/containers/{id}/start",
    summary="Démarre un conteneur géré arrêté",
    responses=ERREUR_401 | ERREUR_403 | ERREUR_404 | ERREUR_409,
)
async def demarrerConteneur(id: str, role: str = Depends(exiger_admin)):
    conteneur = get_managed_container(id)
    response = requests.post(DOCKER + f"/containers/{id}/start", timeout=10)
    if response.status_code == 304:
        raise HTTPException(status_code=409)
    response.raise_for_status()

    data = requests.get(DOCKER + f"/containers/{id}/json", timeout=5).json()
    vm = trouver_vm(conteneur["Name"].lstrip("/"), id_cluster_docker_local())
    if vm:
        changer_statut_vm(vm["id"], "active")
    return {
        "id": data["Id"],
        "name": data["Name"].lstrip("/"),
        "image": data["Config"]["Image"],
        "state": data["State"]["Status"],
    }

@app.delete(
    "/containers/{id}",
    status_code=204,
    summary="Supprime un conteneur géré",
    responses=ERREUR_401 | ERREUR_403 | ERREUR_404,
)
async def supprimerConteneur(id: str, role: str = Depends(exiger_admin)):
    conteneur = get_managed_container(id)
    requests.delete(DOCKER + f"/containers/{id}", params={"force": "true"}, timeout=30).raise_for_status()
    vm = trouver_vm(conteneur["Name"].lstrip("/"), id_cluster_docker_local())
    if vm:
        supprimer_vm(vm["id"])
    return Response(status_code=204)

@app.post(
    "/webhooks/alerts",
    status_code=202,
    summary="Reçoit une alerte et redémarre le conteneur concerné",
    responses=ERREUR_401 | ERREUR_404,
)
async def recevoir_alerte(alerte: Alerte, x_webhook_secret: str | None = Header(default=None)):
    global remediations
    if x_webhook_secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=401)
    conteneur = get_managed_container(alerte.container)
    if conteneur["State"]["Status"] == "running":
        return

    requests.post(DOCKER + f"/containers/{alerte.container}/start", timeout=10).raise_for_status()
    remediations += 1

    vm = trouver_vm(conteneur["Name"].lstrip("/"), id_cluster_docker_local())
    if vm:
        changer_statut_vm(vm["id"], "active")
    


@app.get(
    "/metrics",
    summary="Métriques au format Prometheus (conteneurs gérés, remédiations)",
    response_class=PlainTextResponse,
)
async def metriques():
    response = requests.get(DOCKER + "/containers/json", params={
        "all": "true",
        "filters": '{"label":["adminapi.managed=true"]}',
    }, timeout=5)
    response.raise_for_status()

    etats = {"running": 0, "exited": 0}
    for conteneur in response.json():
        etat = conteneur["State"]
        etats[etat] = etats.get(etat, 0) + 1

    lignes = [
        "# HELP adminapi_containers Nombre de conteneurs gérés, par état.",
        "# TYPE adminapi_containers gauge",
        *[f'adminapi_containers{{state="{etat}"}} {n}' for etat, n in sorted(etats.items())],
        "# HELP adminapi_remediations_total Redémarrages déclenchés par une alerte.",
        "# TYPE adminapi_remediations_total counter",
        f"adminapi_remediations_total {remediations}",
    ]
    return "\n".join(lignes) + "\n"
