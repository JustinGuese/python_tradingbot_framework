{{/*
Lets a job run on either node: tolerate the Oracle ARM node's taint and keep the
running Job pods balanced between the nodes, so its 2 cores do not get all of
them. Not on livetrade-* (real money stays on luxvps). Every image a job using
this runs must be published for arm64.
*/}}
{{- define "tradingbots.anyNode" }}
          tolerations:
          - {key: arch, value: arm64, effect: NoSchedule}
          topologySpreadConstraints:
          - maxSkew: 1
            topologyKey: kubernetes.io/hostname
            whenUnsatisfiable: ScheduleAnyway
            labelSelector:
              matchExpressions:
              - {key: batch.kubernetes.io/controller-uid, operator: Exists}
{{- end }}
