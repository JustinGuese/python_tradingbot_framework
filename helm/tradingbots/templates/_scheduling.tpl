{{/*
Lets a job run on either node and prefers the Oracle ARM node: it fills up to the
pods' resource requests (values.yaml `resources`), the overflow goes to luxvps,
and everything goes there if Oracle is down. Not on livetrade-* (real money stays
on luxvps). Every image a job using this runs must be published for arm64.
*/}}
{{- define "tradingbots.anyNode" }}
          affinity:
            nodeAffinity:
              preferredDuringSchedulingIgnoredDuringExecution:
              - weight: 100
                preference:
                  matchExpressions:
                  - {key: kubernetes.io/arch, operator: In, values: [arm64]}
          tolerations:
          - {key: arch, value: arm64, effect: NoSchedule}
{{- end }}
