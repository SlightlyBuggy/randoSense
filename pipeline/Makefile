# Pipeline jobs image: make -C pipeline release TAG=0.1.0
IMAGE     := myersc6535/randosense-pipeline
ROOT      := ..
HELM_FILE := $(ROOT)/deploy/helm/randosense-pipeline/values.yaml

.PHONY: guard-TAG build push update-helm release deploy run-job pause-map resume-map

guard-TAG:
	@[ -n "$(TAG)" ] || (echo "Error: TAG is required -- usage: make <target> TAG=0.1.0" && exit 1)

build: guard-TAG
	docker build -f Dockerfile -t $(IMAGE):$(TAG) --platform=linux/amd64 $(ROOT)

push: guard-TAG
	docker push $(IMAGE):$(TAG)

update-helm: guard-TAG
	sed -i '' 's/^  tag: .*/  tag: "$(TAG)"/' $(HELM_FILE)
	@echo "Updated $(HELM_FILE) to tag: $(TAG)"

release: build push update-helm
	@echo "Released $(IMAGE):$(TAG) and updated helm values"

deploy:
	cd $(ROOT)/../homelab && helmfile sync -l name=randosense-pipeline

# Start a cluster job now instead of waiting for its schedule: make -C pipeline run-job JOB=garmin-sync
run-job:
	@[ -n "$(JOB)" ] || (echo "Error: JOB is required -- usage: make run-job JOB=garmin-sync" && exit 1)
	kubectl create job -n default --from=cronjob/randosense-pipeline-$(JOB) $(JOB)-manual-$$(date +%s)

# Only one side publishes the public map: pause the cluster's map job before publishing by hand.
pause-map:
	kubectl patch cronjob -n default randosense-pipeline-gold -p '{"spec":{"suspend":true}}'

resume-map:
	kubectl patch cronjob -n default randosense-pipeline-gold -p '{"spec":{"suspend":false}}'
