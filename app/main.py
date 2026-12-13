from fastapi import FastAPI, HTTPException, Response, Depends
import os
import requests
import json
from app.netbox_client import id_cluster_docker_local, creer_vm, trouver_vm, changer_statut_vm, supprimer_vm
from typing import Literal
from pydantic import BaseModel, Field
from app.securite import exiger_lecture, exiger_admin, WEBHOOK_SECRET
from fastapi import FastAPI, HTTPException, Response, Depends, Header

DOCKER = os.environ.get("DOCKER_API_URL", "http://127.0.0.1:2375")

app = FastAPI()


Image = Literal["nginx:alpine", "redis:alpine", "httpd:alpine"]


class ConteneurACreer(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,30}$")
    image: Image

class Alerte(BaseModel):
    alert: Literal["container_down"]
    container: str = Field(pattern=r"^[a-z][a-z0-9-]{1,30}$")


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

@app.get("/health")
async def root():
    return {"status": "ok"}

@app.get("/containers")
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

@app.get("/containers/{id}")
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

@app.post("/containers", status_code=201)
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

@app.post("/containers/{id}/stop")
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


@app.post("/containers/{id}/start")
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

@app.delete("/containers/{id}", status_code=204)
async def supprimerConteneur(id: str, role: str = Depends(exiger_admin)):
    conteneur = get_managed_container(id)
    requests.delete(DOCKER + f"/containers/{id}", params={"force": "true"}, timeout=30).raise_for_status()
    vm = trouver_vm(conteneur["Name"].lstrip("/"), id_cluster_docker_local())
    if vm:
        supprimer_vm(vm["id"])
    return Response(status_code=204)

@app.post("/webhooks/alerts", status_code=202)
async def recevoir_alerte(alerte: Alerte, x_webhook_secret: str | None = Header(default=None)):
    if x_webhook_secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=401)
    conteneur = get_managed_container(alerte.container)
    if conteneur["State"]["Status"] == "running":
        return

    requests.post(DOCKER + f"/containers/{alerte.container}/start", timeout=10).raise_for_status()

    vm = trouver_vm(conteneur["Name"].lstrip("/"), id_cluster_docker_local())
    if vm:
        changer_statut_vm(vm["id"], "active")
    