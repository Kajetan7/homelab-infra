# homelab-infra

Personal Azure infrastructure as code (Terraform) for the portfolio site `mroske.pro` and a
single-VM k3s homelab. This repository is **public**: never commit secrets, subscription IDs,
IP allowlists, or state.

## Layout

- `cv-page/`: Azure App Service (Linux, B1) running the MkDocs image `kajetan7/homelab:latest`
  from Docker Hub, with custom domains and managed certificates. State key `terraform.tfstate` in
  container `tfstate`.
- `k3s-lab-vm/`: Ubuntu VM with public IP and NSG, bootstrapped by `cloud-init.yaml` (installs k3s
  and ArgoCD, then applies `k3s-lab-vm/bootstrap/argocd`, an app-of-apps pointing to
  `Kajetan7/homelab-apps`). State in container `tfstate-k3s-lab`.
- Remote state: storage account `tfstatewesa` in `RG-admin-data` (azurerm backend).
- `.github/workflows/cv-page.yaml`, `k3s-vm.yaml`: manual `workflow_dispatch` apply/destroy using
  `AZURE_CREDENTIALS` and other repository secrets.

## Rules

- Agents never run `terraform apply`, `destroy`, `import`, or `state` commands, and never call
  `az` mutations. Validate with `terraform fmt -check -recursive` and, per stack,
  `terraform init -backend=false && terraform validate`. Apply happens only through the manual
  workflows after the owner merges.
- Keep costs minimal (cheapest SKUs that work, deallocate-friendly VM). State the monthly cost
  impact of any new resource in the PR.
- Variables with secrets must be `sensitive = true` and come from `TF_VAR_*` secrets in workflows.
- Restrict NSG rules to explicit CIDRs; never widen SSH to `0.0.0.0/0` by default.
- Known debt (do not copy): `azurerm_app_service_plan` is deprecated in favour of
  `azurerm_service_plan`; `k3s-lab-vm/variabes.tf` file name typo; workflows use
  `actions/checkout@v3` and `azure/login@v1` with JSON credentials instead of OIDC.
- Changes to `cloud-init.yaml` only affect newly created VMs; say so in the PR.
