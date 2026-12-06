# ADR 0015: Model weights and the vLLM image come from S3, not through the NAT

- **Status:** Accepted
- **Date:** 2026-12-05

## Context
Incident #14: Phases 1–4 spent ~$20 moving bytes and ~$7 on compute. Each
vLLM cold start downloaded ~15 GB of weights from Hugging Face, and each new
GPU node pulled a ~10 GB image from Docker Hub, all through a single NAT
gateway ($0.045/GB) and, when Karpenter put the GPU in another zone, across
zones as well ($0.01/GB each way).

## Options considered
- **One NAT gateway per zone:** removes the cross-zone charge, not the per-GB
  fee, and adds ~$0.135/h for three more NAT gateways.
- **Bake the weights into the image or an EBS snapshot:** fast, but a 25 GB
  image or a snapshot per model revision, rebuilt for every change, and
  Karpenter's node class would carry a snapshot ID.
- **vLLM streaming the weights straight from S3** (`--load-format
  runai_streamer`): no copy step, but depends on the image's optional
  extras and gives no cache on the node.
- **S3 for weights, ECR for the image, a free S3 gateway endpoint, and a
  copy on the node's disk.**

## Decision
The last. Weights live at `s3://<project>-models-<account>/hf/<model>/<revision>/`
and the pod's two images (vLLM, and the AWS CLI its init container uses) in ECR, both created by `bootstrap` so they outlive the
environment, both filled once by `.github/workflows/mirror.yml` on a GitHub
runner. The VPC has an S3 gateway endpoint. vLLM's init container syncs the
pinned revision to `/var/lib/llm-models` on the node with a read-only Pod
Identity role; vLLM serves that path offline.

## Consequences
- Model and image bytes take no NAT and no cross-zone charge. Expected NAT
  traffic per session falls from tens or hundreds of GB to well under one
  (container images for small add-ons, API calls, the aws-cli image); the
  next session measures it with `scripts/nat-bytes.sh`.
- Storage: ~15 GB in S3 (~$0.35/month) and the image in ECR (~$1/month),
  paid all month, against roughly $1.00 of NAT and cross-zone charges per
  cold start for the weights alone (15 GB × $0.045, plus $0.02/GB if the
  GPU is in another zone), and ~$0.65 more for the image on each new node.
- A new model revision or vLLM version is two steps now: pin it, then run
  the mirror workflow. `scripts/_vllm.sh` refuses to start a GPU until both
  are in AWS, so forgetting the second step costs nothing.
- `hostPath` gives the pod write access to a directory on the node. It's a
  dedicated, GPU-only node that runs nothing else, and the namespace has no
  Pod Security level that would forbid it; a shared cluster would want a
  CSI-backed volume instead.
- Measured 2026-12-05: 0.39 GB through the NAT for a cold start and a
  restart (was 48–211 GB per GPU session), $0.11 of "EC2 - Other" for the
  day (was $14.38). The weights copy from S3 in 73 s; a restart on the same
  node copies nothing.
- The cold start did **not** get faster (478 s, against 441 s in Phase 2):
  the model copy got quicker, but the 10 GB image pull from ECR takes
  3 minutes and loading and compiling ~2 m 45 s. Cutting it further would
  mean a smaller image or pre-pulling it onto the node (a Karpenter node
  class with the image in its AMI or a snapshot), not more bandwidth.
