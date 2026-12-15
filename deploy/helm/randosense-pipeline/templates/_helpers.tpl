{{- define "randosense-pipeline.fullname" -}}
{{- printf "%s" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "randosense-pipeline.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "randosense-pipeline.securityContext" -}}
runAsNonRoot: true
runAsUser: 65534
runAsGroup: 65534
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: {drop: [ALL]}
{{- end -}}

{{- define "randosense-pipeline.r2Env" -}}
{{- /* R2 credentials for one bucket from one Secret: (list <bucket env name> <secret name>) */ -}}
{{- $bucket := index . 0 }}{{- $secret := index . 1 }}
- name: R2_{{ $bucket }}_ENDPOINT
  valueFrom: {secretKeyRef: {name: {{ $secret }}, key: endpoint}}
- name: R2_{{ $bucket }}_ACCESS_KEY_ID
  valueFrom: {secretKeyRef: {name: {{ $secret }}, key: access_key_id}}
- name: R2_{{ $bucket }}_SECRET_ACCESS_KEY
  valueFrom: {secretKeyRef: {name: {{ $secret }}, key: secret_access_key}}
{{- end -}}
