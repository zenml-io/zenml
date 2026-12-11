---
description: Orchestrating your pipelines to run on Kubernetes clusters.
---

# Kubernetes Orchestrator

Using the ZenML `kubernetes` integration, you can orchestrate and scale your ML pipelines on a [Kubernetes](https://kubernetes.io/) cluster without writing a single line of Kubernetes code.

The orchestrator uses standard Kubernetes APIs and works on managed cloud clusters (EKS, GKE, AKS), enterprise platforms like Red Hat OpenShift and SUSE Rancher, and self-managed clusters on-premises or in your own cloud.

This Kubernetes-native orchestrator is a minimalist, lightweight alternative to other distributed orchestrators like Airflow or Kubeflow.

Overall, the Kubernetes orchestrator is quite similar to the Kubeflow orchestrator in that it runs each pipeline step in a separate Kubernetes pod. However, the orchestration of the different pods is not done by Kubeflow but by a separate master pod that orchestrates the step execution via topological sort.

Compared to Kubeflow, this means that the Kubernetes-native orchestrator is faster and much simpler since you do not need to install and maintain Kubeflow on your cluster. The Kubernetes-native orchestrator is an ideal choice for teams in need of distributed orchestration that do not want to go with a fully-managed offering.

{% hint style="warning" %}
This component is only meant to be used within the context of a [remote ZenML deployment scenario](https://docs.zenml.io/getting-started/deploying-zenml/). Usage with a local ZenML deployment may lead to unexpected behavior!
{% endhint %}

## When to use it

You should use the Kubernetes orchestrator if:

* you already have a Kubernetes cluster—managed cloud, Red Hat OpenShift, SUSE Rancher, or self-managed on-premises.
* you're looking for a lightweight way of running your pipelines on Kubernetes.
* you're not willing to maintain [Kubeflow Pipelines](kubeflow.md) on your Kubernetes cluster.
* you're not interested in paying for managed solutions like [Vertex](vertex.md).

## How to deploy it

The Kubernetes orchestrator requires a Kubernetes cluster (version 1.21 or higher recommended).

There are many ways to deploy a Kubernetes cluster using different cloud providers or on your custom infrastructure, and we can't possibly cover all of them, but you can check out our [production guide](https://docs.zenml.io/user-guides/production-guide).

If the Kubernetes cluster is deployed remotely, another prerequisite is to deploy and connect to a [remote ZenML server](https://docs.zenml.io/getting-started/deploying-zenml/).

## How to use it

To use the Kubernetes orchestrator, we need:

*   The ZenML `kubernetes` integration installed. If you haven't done so, run

    ```shell
    zenml integration install kubernetes
    ```
* [Docker](https://www.docker.com) installed and running.
* A [remote artifact store](../artifact-stores/README.md) as part of your stack.
* A [remote container registry](../container-registries/README.md) as part of your stack.
* A Kubernetes cluster [deployed](kubernetes.md#how-to-deploy-it) (version 1.21 or higher recommended)
* [kubectl](https://kubernetes.io/docs/tasks/tools/#kubectl) installed and the name of the Kubernetes configuration context which points to the target cluster (i.e. run`kubectl config get-contexts` to see a list of available contexts) . This is optional (see below).

{% hint style="info" %}
It is recommended that you set up [a Service Connector](https://docs.zenml.io/how-to/infrastructure-deployment/auth-management/service-connectors-guide) and use it to connect ZenML Stack Components to the remote Kubernetes cluster, especially If you are using a Kubernetes cluster managed by a cloud provider like AWS, GCP or Azure, This guarantees that your Stack is fully portable on other environments and your pipelines are fully reproducible.
{% endhint %}

We can then register the orchestrator and use it in our active stack. This can be done in two ways:

1.  If you have [a Service Connector](https://docs.zenml.io/how-to/infrastructure-deployment/auth-management/service-connectors-guide) configured to access the remote Kubernetes cluster, you no longer need to set the `kubernetes_context` attribute to a local `kubectl` context. In fact, you don't need the local Kubernetes CLI at all. You can [connect the stack component to the Service Connector](https://docs.zenml.io/how-to/infrastructure-deployment/auth-management/service-connectors-guide#connect-stack-components-to-resources) instead:

    ```
    $ zenml orchestrator register <ORCHESTRATOR_NAME> --flavor kubernetes
    Running with active stack: 'default' (repository)
    Successfully registered orchestrator `<ORCHESTRATOR_NAME>`.

    $ zenml service-connector list-resources --resource-type kubernetes-cluster -e
    The following 'kubernetes-cluster' resources can be accessed by service connectors:
    ┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┯━━━━━━━━━━━━━━━━━━━━━━━┯━━━━━━━━━━━━━━━━┯━━━━━━━━━━━━━━━━━━━━━━━┯━━━━━━━━━━━━━━━━━━━━━┓
    ┃             CONNECTOR ID             │ CONNECTOR NAME        │ CONNECTOR TYPE │ RESOURCE TYPE         │ RESOURCE NAMES      ┃
    ┠──────────────────────────────────────┼───────────────────────┼────────────────┼───────────────────────┼─────────────────────┨
    ┃ e33c9fac-5daa-48b2-87bb-0187d3782cde │ aws-iam-multi-eu      │ 🔶 aws         │ 🌀 kubernetes-cluster │ kubeflowmultitenant ┃
    ┃                                      │                       │                │                       │ zenbox              ┃
    ┠──────────────────────────────────────┼───────────────────────┼────────────────┼───────────────────────┼─────────────────────┨
    ┃ ed528d5a-d6cb-4fc4-bc52-c3d2d01643e5 │ aws-iam-multi-us      │ 🔶 aws         │ 🌀 kubernetes-cluster │ zenhacks-cluster    ┃
    ┠──────────────────────────────────────┼───────────────────────┼────────────────┼───────────────────────┼─────────────────────┨
    ┃ 1c54b32a-4889-4417-abbd-42d3ace3d03a │ gcp-sa-multi          │ 🔵 gcp         │ 🌀 kubernetes-cluster │ zenml-test-cluster  ┃
    ┗━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┷━━━━━━━━━━━━━━━━━━━━━━━┷━━━━━━━━━━━━━━━━┷━━━━━━━━━━━━━━━━━━━━━━━┷━━━━━━━━━━━━━━━━━━━━━┛

    $ zenml orchestrator connect <ORCHESTRATOR_NAME> --connector aws-iam-multi-us
    Running with active stack: 'default' (repository)
    Successfully connected orchestrator `<ORCHESTRATOR_NAME>` to the following resources:
    ┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┯━━━━━━━━━━━━━━━━━━┯━━━━━━━━━━━━━━━━┯━━━━━━━━━━━━━━━━━━━━━━━┯━━━━━━━━━━━━━━━━━━┓
    ┃             CONNECTOR ID             │ CONNECTOR NAME   │ CONNECTOR TYPE │ RESOURCE TYPE         │ RESOURCE NAMES   ┃
    ┠──────────────────────────────────────┼──────────────────┼────────────────┼───────────────────────┼──────────────────┨
    ┃ ed528d5a-d6cb-4fc4-bc52-c3d2d01643e5 │ aws-iam-multi-us │ 🔶 aws         │ 🌀 kubernetes-cluster │ zenhacks-cluster ┃
    ┗━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┷━━━━━━━━━━━━━━━━━━┷━━━━━━━━━━━━━━━━┷━━━━━━━━━━━━━━━━━━━━━━━┷━━━━━━━━━━━━━━━━━━┛

    # Register and activate a stack with the new orchestrator
    $ zenml stack register <STACK_NAME> -o <ORCHESTRATOR_NAME> ... --set
    ```
2.  if you don't have a Service Connector on hand and you don't want to [register one](https://docs.zenml.io/how-to/infrastructure-deployment/auth-management/service-connectors-guide#register-service-connectors) , the local Kubernetes `kubectl` client needs to be configured with a configuration context pointing to the remote cluster. The `kubernetes_context` stack component must also be configured with the value of that context:

    ```shell
    zenml orchestrator register <ORCHESTRATOR_NAME> \
        --flavor=kubernetes \
        --kubernetes_context=<KUBERNETES_CONTEXT>

    # Register and activate a stack with the new orchestrator
    zenml stack register <STACK_NAME> -o <ORCHESTRATOR_NAME> ... --set
    ```

{% hint style="info" %}
ZenML will build a Docker image called `<CONTAINER_REGISTRY_URI>/zenml:<PIPELINE_NAME>` which includes your code and use it to run your pipeline steps in Kubernetes. Check out [this page](https://docs.zenml.io/how-to/customize-docker-builds/) if you want to learn more about how ZenML builds these images and how you can customize them.
{% endhint %}

You can now run any ZenML pipeline using the Kubernetes orchestrator:

```shell
python file_that_runs_a_zenml_pipeline.py
```

If all went well, you should now see the logs of all Kubernetes pods in your terminal, and when running `kubectl get pods -n zenml`, you should also see that a pod was created in your cluster for each pipeline step.

### Interacting with pods via kubectl

For debugging, it can sometimes be handy to interact with the Kubernetes pods directly via kubectl. To make this easier, we have added the following labels to all pods:

* `run`: the name of the ZenML run.
* `pipeline`: the name of the ZenML pipeline associated with this run.

E.g., you can use these labels to manually delete all pods related to a specific pipeline:

```shell
kubectl delete pod -n zenml -l pipeline=kubernetes_example_pipeline
```

ZenML sanitizes these label values before sending them to Kubernetes. Invalid
characters are replaced, leading/trailing punctuation is removed, and values are
truncated to fit Kubernetes label limits. In practice, a pipeline called
`My GPU Pipeline!!!` will not appear as that exact string in a label selector.
If a selector using the raw name does not match anything, inspect one of the
created pods first:

```shell
kubectl get pods -n zenml --show-labels
```

Then copy the sanitized label value from Kubernetes.

### Additional configuration

Some configuration options for the Kubernetes orchestrator can only be set through the orchestrator config when you register it (and cannot be changed per-run or per-step through the settings):

- **`incluster`** (default: False): If `True`, the orchestrator will attempt to load the in-cluster Kubernetes configuration and run the pipeline inside the same cluster it is running in, ignoring the `kubernetes_context`. If this fails, the orchestrator will fall back to using the linked service connector or the configured `kubernetes_context` configuration if provided, in that order.
- **`kubernetes_context`**: The name of the Kubernetes context to use for running pipelines (ignored if using a service connector or `incluster`).
- **`kubernetes_namespace`** (default: "zenml"): The Kubernetes namespace to use for running the pipelines. The namespace must already exist in the Kubernetes cluster. In that namespace, it will automatically create a Kubernetes service account called `zenml-service-account` and grant it `edit` RBAC role in that namespace.
- **`local`** (default: False): If `True`, the orchestrator assumes it is connected to a local Kubernetes cluster and enables additional validations and operations for local development.
- **`skip_local_validations`** (default: False): If `True`, skips the local validations that would otherwise be performed when `local` is set.
- **`parallel_step_startup_waiting_period`**: How long (in seconds) to wait between starting parallel steps, useful for distributing server load in highly parallel pipelines.
- **`pass_zenml_token_as_secret`** (default: False): By default, the Kubernetes orchestrator will pass a short-lived API token to authenticate to the ZenML server as an environment variable as part of the Pod manifest. If you want this token to be stored in a Kubernetes secret instead, set `pass_zenml_token_as_secret=True` when registering your orchestrator. If you do so, make sure the service connector that you configure for your has permissions to create Kubernetes secrets. Additionally, the service account used for the Pods running your pipeline must have permissions to delete secrets, otherwise the cleanup will fail and you'll be left with orphaned secrets.

The following configuration options can be set either through the orchestrator config or overridden using `KubernetesOrchestratorSettings` (at the pipeline or step level):

- **`synchronous`** (default: True): If `True`, the client waits for all steps to finish; if `False`, the pipeline runs asynchronously.
- **`timeout`** (default: 0): How many seconds to wait for synchronous runs. `0` means to wait indefinitely.
- **`stream_step_logs`** (default: True): If `True`, the orchestrator pod will stream the logs of the step pods.
- **`service_account_name`**: The name of a Kubernetes service account to use for running the pipelines. If configured, it must point to an existing service account in the default or configured `namespace` that has associated RBAC roles granting permissions to create and manage pods in that namespace. This can also be configured as an individual pipeline setting in addition to the global orchestrator setting.
- **`step_pod_service_account_name`**: Name of the service account to use for the step pods. If not set, the step pods fall back to `service_account_name`; if that is not set either, they run with the namespace's `default` service account. Note that `pod_settings` has no service account field, so `pod_settings={"service_account_name": ...}` is accepted but ignored.
- **`privileged`** (default: False): If the container should be run in privileged mode.
- **`pod_settings`**: Node selectors, labels, affinity, and tolerations, secrets, environment variables, image pull secrets, image pull policy, the scheduler name and additional arguments to apply to the Kubernetes Pods running the steps of your pipeline. These can be either specified using the Kubernetes model objects or as dictionaries.
- **`orchestrator_pod_settings`**: Node selectors, labels, affinity, tolerations, secrets, environment variables, image pull secrets and image pull policy to apply to the Kubernetes Pod that is responsible for orchestrating the pipeline and starting the other Pods. These can be either specified using the Kubernetes model objects or as dictionaries.
  - If you're specifying `init_containers` as part of the `additional_pod_spec_args` of the pod settings, you can use an `"{{ image }}"` placeholder string. This placeholder will be replaced by the image that is also used to run the orchestration or step container.
  - The orchestrator pod only uses `orchestrator_pod_settings`. If you reuse the same image tag and want every pod (both orchestrator and steps) to pull the latest image, you must set the `image_pull_policy` in both `pod_settings` and `orchestrator_pod_settings`.
- **`pod_name_prefix`**: Prefix for the pod names. A random suffix and the step name will be appended to create unique pod names.
- **`pod_startup_timeout`** (default: 600): The maximum time to wait for a pending step pod to start (in seconds). The orchestrator will delete the pending pod after this time has elapsed and raise an error. If configured, the `pod_failure_retry_delay` and `pod_failure_backoff` settings will also be used to calculate the delay between retries.
- **`pod_failure_max_retries`** (default: 3): The maximum number of retries to create a step pod that fails to start.
- **`pod_failure_retry_delay`** (default: 10): The delay (in seconds) between retries to create a step pod that fails to start.
- **`pod_failure_backoff`** (default: 1.0): The backoff factor for pod failure retries and pod startup retries.
- **`backoff_limit_margin`** (default 0): The value to add to the backoff limit in addition to the [step retries](../../how-to/steps-pipelines/advanced_features.md#automatic-step-retries). The retry configuration defined on
the step defines the maximum number of retries that the server will accept for a step. For this orchestrator, this controls how often the
job running the step will try to start the step pod. There are some circumstances however where the job will start the pod, but the pod
doesn't actually get to the point of running the step. That means the server will not receive the maximum amount of retry requests,
which in turn causes other inconsistencies like wrong step statuses. To mitigate this, this attribute allows to add a margin to the
backoff limit. This means that the job will retry the pod startup for the configured amount of times plus the margin, which increases
the chance of the server receiving the maximum amount of retry requests.
- **`fail_on_container_waiting_reasons`**: List of container waiting reasons that should cause the job to fail immediately. This should be set to a list of nonrecoverable reasons, which if found in any
`pod.status.containerStatuses[*].state.waiting.reason` of a job pod, should cause the job to fail immediately.
- **`job_monitoring_interval`** (default 3): The interval in seconds to monitor the job. Each interval is used to check for container issues and streaming logs for the job pods.
- **`max_parallelism`**: By default the Kubernetes orchestrator immediately spins up a pod for every step that can run already because all its upstream steps have finished. For pipelines with many parallel steps, it can be desirable to limit the amount of parallel steps in order to reduce the load on the Kubernetes cluster. This option can be used to specify the maximum amount of steps pods that can be running at any time.
- **`successful_jobs_history_limit`**, **`failed_jobs_history_limit`**, **`ttl_seconds_after_finished`**: Control the cleanup behavior of jobs and pods created by the orchestrator.
- **`concurrency_policy`**: CronJob concurrency policy for scheduled pipelines. Controls whether concurrent job executions are allowed. Valid values: `Allow` (Kubernetes default), `Forbid`, `Replace`. Only applies when a pipeline has a cron schedule.
- **`starting_deadline_seconds`**: CronJob starting deadline in seconds for scheduled pipelines. If a scheduled run misses its trigger time, it can still start within this window. Only applies when a pipeline has a cron schedule. Note: this is different from `active_deadline_seconds`, which limits how long a *running* job can execute.
- **`prevent_orchestrator_pod_caching`** (default: False): If `True`, the orchestrator pod will not try to compute cached steps before starting the step pods.

### Workspace account annotations

The Kubernetes orchestrator and Kubernetes step operator add
`zenml.io/workspace-user-id: "<workspace-account-uuid>"` to Job and Pod
annotations, including scheduled templates. The Run:AI step operator adds the
same annotation through its workload specification.

The value is the authenticated ZenML workspace account ID, which may identify a
service account. It differs from the client/analytics UUID in `ZENML_USER_ID`.
Look it up using `/api/v1/users/{id}?hydrate=true` on the workspace API; in
ZenML Pro, `metadata.external_user_id` links to the Pro account.

Custom annotations are preserved; ZenML overrides a conflicting workspace user
annotation. This metadata alone is not proof of identity for granting permissions.

### Running with an externally synchronized Linux identity

When ZenML Pro is configured to synchronize numeric Linux UID and GID claims
from an external OIDC provider, the Kubernetes orchestrator automatically runs
the orchestration pod and all step containers as that user. ZenML sets
`runAsUser` and `runAsGroup` on the pod and every container. These synchronized
values take precedence over conflicting pod settings; unrelated security
settings such as `fsGroup`, seccomp, capabilities, and supplemental groups are
preserved.

The UID and GID are applied independently. A synchronized UID sets
`runAsUser`, while a synchronized GID sets `runAsGroup`. Missing values are
omitted, while unexpected non-positive or non-integer values produce a warning
and are ignored. ZenML does not derive `fsGroup` from the synchronized GID;
administrators can configure it explicitly through the existing pod settings.
On OpenShift, the applicable SCC must permit the requested UID, GID, and any
configured `fsGroup`. For an existing scheduled pipeline, update or recreate
its Kubernetes CronJob after the identity has synchronized so the stored pod
template includes the security context.

#### Kubernetes permissions and service accounts

For production setups, use separate identities for:

1. the identity that starts the orchestrator job (typically via a linked Service
   Connector),
2. the service account used by the orchestrator pod,
3. the service account used by step pods.

Using one service account for all three works, but it is broader than
necessary.

**Starter identity (Service Connector / kubeconfig identity)**

Minimum permissions to start a non-scheduled orchestrator run:

- `batch/jobs`: `create`

Common optional permissions:

- For synchronous startup monitoring from the submitter:
  - `batch/jobs`: `get`
  - `core/pods`: `list`
  - `core/pods/log`: `get`
- For scheduled pipelines (CronJobs):
  - `batch/cronjobs`: `create`, `patch`, `delete`
- If `pass_zenml_token_as_secret=True`:
  - `core/secrets`: `create`, `patch`, `delete`
- If you let ZenML auto-create the default `zenml-service-account`:
  - `core/serviceaccounts`: `create`
  - `rbac.authorization.k8s.io/rolebindings`: `create`

**Orchestrator pod service account (`service_account_name`)**

The orchestrator pod launches and monitors step jobs. It needs:

- `batch/jobs`: `create`, `get`, `list`, `patch`, `delete`
- `core/pods`: `get`, `list`
- `core/pods/log`: `get`

If `pass_zenml_token_as_secret=True`, also grant:

- `core/secrets`: `delete`

**Step pod service account (`step_pod_service_account_name`)**

Step containers do not need Kubernetes API access for normal execution in this
orchestrator flow. Unless your step code explicitly calls the Kubernetes API,
you can keep this account with no additional Kubernetes RBAC grants.

The step pods use `step_pod_service_account_name` if it is set, otherwise
`service_account_name`, otherwise the namespace's `default` service account.
Set it through the orchestrator settings, not through `pod_settings`:
`KubernetesPodSettings` has no `service_account_name` field, and an unknown
key passed to `pod_settings` is accepted without error and never applied.

In [dynamic pipelines](../../how-to/steps-pipelines/dynamic_pipelines.md),
steps with `runtime="isolated"` run in their own step pods and use this service
account as well. Inline steps run inside the orchestrator pod, so they use the
orchestrator pod's service account.

```python
from zenml.integrations.kubernetes.flavors.kubernetes_orchestrator_flavor import KubernetesOrchestratorSettings
from kubernetes.client.models import V1Toleration

kubernetes_settings = KubernetesOrchestratorSettings(
    pod_settings={
        "node_selectors": {
            "cloud.google.com/gke-nodepool": "ml-pool",
            "kubernetes.io/arch": "amd64"
        },
        "affinity": {
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [
                        {
                            "matchExpressions": [
                                {
                                    "key": "gpu-type",
                                    "operator": "In",
                                    "values": ["nvidia-tesla-v100", "nvidia-tesla-p100"]
                                }
                            ]
                        }
                    ]
                }
            }
        },
        "tolerations": [
            V1Toleration(
                key="gpu",
                operator="Equal",
                value="present",
                effect="NoSchedule"
            ),
            V1Toleration(
                key="high-priority",
                operator="Exists",
                effect="PreferNoSchedule"
            )
        ],
        "resources": {
            "requests": {
                "cpu": "2",
                "memory": "4Gi",
                "nvidia.com/gpu": "1"
            },
            "limits": {
                "cpu": "4",
                "memory": "8Gi",
                "nvidia.com/gpu": "1"
            }
        },
        "annotations": {
            "prometheus.io/scrape": "true",
            "prometheus.io/port": "8080"
        },
        "volumes": [
            {
                "name": "data-volume",
                "persistentVolumeClaim": {
                    "claimName": "ml-data-pvc"
                }
            },
            {
                "name": "config-volume",
                "configMap": {
                    "name": "ml-config"
                }
            }
        ],
        "volume_mounts": [
            {
                "name": "data-volume",
                "mountPath": "/mnt/data"
            },
            {
                "name": "config-volume",
                "mountPath": "/etc/ml-config",
                "readOnly": True
            }
        ],
        "env": [
            {
                "name": "MY_ENVIRONMENT_VARIABLE",
                "value": "1",
            }
        ],
        "env_from": [
            {
                "secretRef": {
                    "name": "secret-name",
                }
            }
        ],
        "host_ipc": True,
        "image_pull_secrets": ["regcred", "gcr-secret"],
        "image_pull_policy": "Always",
        "labels": {
            "app": "ml-pipeline",
            "environment": "production",
            "team": "data-science"
        },
        # Pass values for any additional PodSpec attribute here, e.g.
        # a deadline after which the pod should be killed
        "additional_pod_spec_args": {
            "active_deadline_seconds": 30
        }
    },
    orchestrator_pod_settings={
        "node_selectors": {
            "cloud.google.com/gke-nodepool": "orchestrator-pool"
        },
        "resources": {
            "requests": {
                "cpu": "1",
                "memory": "2Gi"
            },
            "limits": {
                "cpu": "2",
                "memory": "4Gi"
            }
        },
        "labels": {
            "app": "zenml-orchestrator",
            "component": "pipeline-runner"
        }
    },
    service_account_name="zenml-pipeline-runner"
)

@pipeline(
    settings={
        "orchestrator": kubernetes_settings
    }
)
def my_kubernetes_pipeline():
    # Your pipeline steps here
    ...
```

### Define settings on the step level

You can also define settings on the step level, which will override the settings defined at the pipeline level. This is helpful when you want to run a specific step with a different configuration like affinity for more powerful hardware or a different Kubernetes service account. Learn more about the hierarchy of settings [here](https://docs.zenml.io/concepts/steps_and_pipelines/configuration).

```python
k8s_settings = KubernetesOrchestratorSettings(
    pod_settings={
        "node_selectors": {
            "cloud.google.com/gke-nodepool": "gpu-pool",
        },
        "tolerations": [
            V1Toleration(
                key="gpu",
                operator="Equal",
                value="present",
                effect="NoSchedule"
            ),
        ]
    }
)

@step(settings={"orchestrator": k8s_settings})
def train_model(data: dict) -> None:
    ...


@pipeline() 
def simple_ml_pipeline(parameter: int):
    ...
```

This code will now run the `train_model` step on a GPU-enabled node in the `gpu-pool` node pool while the rest of the pipeline can run on ordinary nodes.

To run a single step under its own Kubernetes service account (for example, one bound to a cloud identity with access to a specific bucket), set `step_pod_service_account_name` on that step. This is a top-level orchestrator setting, not part of `pod_settings`:

```python
@step(
    settings={
        "orchestrator": KubernetesOrchestratorSettings(
            step_pod_service_account_name="train-model-sa",
        )
    }
)
def train_model(data: dict) -> None:
    ...
```

The same override in a YAML config file:

```yaml
steps:
  train_model:
    settings:
      orchestrator.kubernetes:
        step_pod_service_account_name: train-model-sa
```

Check out the [SDK docs](https://sdkdocs.zenml.io/latest/integration_code_docs/integrations-kubernetes.html#zenml.integrations.kubernetes) for a full list of available attributes and [this docs page](https://docs.zenml.io/concepts/steps_and_pipelines/configuration) for more information on how to specify settings.

For more information and a full list of configurable attributes of the Kubernetes orchestrator, check out the [SDK Docs](https://sdkdocs.zenml.io/latest/integration_code_docs/integrations-kubernetes.html#zenml.integrations.kubernetes) .

### Enabling CUDA for GPU-backed hardware

Note that if you wish to use this orchestrator to run steps on a GPU, you will need to follow [the instructions on this page](https://docs.zenml.io/user-guides/tutorial/distributed-training/) to ensure that it works. It requires adding some extra settings customization and is essential to enable CUDA for the GPU to give its full acceleration.

### Running scheduled pipelines with Kubernetes

The Kubernetes orchestrator supports scheduling pipelines through Kubernetes CronJobs. This feature allows you to run your pipelines on a recurring schedule without manual intervention.

#### How scheduling works

When you add a schedule to a pipeline running on the Kubernetes orchestrator, ZenML:

1. Creates a Kubernetes CronJob resource instead of a regular Pod
2. Configures the CronJob to use the same container image, command, and settings as your pipeline
3. Sets the CronJob's schedule field to match your provided cron expression

The Kubernetes scheduler then takes over and handles executing your pipeline on schedule.

#### Setting up a scheduled pipeline

You can add a schedule to your pipeline using the `Schedule` class:

```python
from zenml.config.schedule import Schedule
from zenml import pipeline

@pipeline()
def my_kubernetes_pipeline():
    # Your pipeline steps here
    ...

# Create a schedule using a cron expression
schedule = Schedule(cron_expression="5 2 * * *")  # Runs at 2:05 AM daily

# Attach the schedule to your pipeline
scheduled_pipeline = my_kubernetes_pipeline.with_options(schedule=schedule)

# Run the pipeline once to register the schedule
scheduled_pipeline()
```

#### Customizing CronJob behavior

You can customize the CronJob configuration using `KubernetesOrchestratorSettings`. This is useful when your cluster has specific policies for CronJob resources:

```python
from zenml.integrations.kubernetes.flavors import KubernetesOrchestratorSettings

k8s_settings = KubernetesOrchestratorSettings(
    concurrency_policy="Forbid",            # Prevent concurrent job executions
    starting_deadline_seconds=20,           # Missed-schedule start window
    successful_jobs_history_limit=2,        # Keep last 2 successful jobs
    failed_jobs_history_limit=1,            # Keep last 1 failed job
    active_deadline_seconds=180,            # Job runtime limit (3 minutes)
    orchestrator_job_backoff_limit=2,       # Max retries before marking failed
    ttl_seconds_after_finished=3600,        # Cleanup completed jobs after 1 hour
    pod_stop_grace_period=90,               # Graceful shutdown window
)

scheduled_pipeline = my_kubernetes_pipeline.with_options(
    schedule=schedule,
    settings={"orchestrator.kubernetes": k8s_settings},
)
scheduled_pipeline()
```

{% hint style="info" %}
`starting_deadline_seconds` controls how late a CronJob can start after its scheduled time (missed-schedule window), while `active_deadline_seconds` limits how long a running job can execute (runtime timeout). These are independent settings that apply at different stages of the job lifecycle.
{% endhint %}

Cron expressions follow the standard format (`minute hour day-of-month month day-of-week`):

* `"0 * * * *"` - Run hourly at the start of the hour
* `"0 0 * * *"` - Run daily at midnight
* `"0 0 * * 0"` - Run weekly on Sundays at midnight
* `"0 0 1 * *"` - Run monthly on the 1st at midnight

#### Verifying your scheduled pipeline

To check that your pipeline has been scheduled correctly:

1. Using the ZenML CLI:
```shell
zenml pipeline schedule list
```

2. Using kubectl to check the created CronJob:
```shell
kubectl get cronjobs -n zenml
kubectl describe cronjob <cronjob-name> -n zenml
```

The CronJob name will be based on your pipeline name with a random suffix for uniqueness.

#### Managing scheduled pipelines

To view your scheduled jobs and their status:

```shell
# List all CronJobs
kubectl get cronjobs -n zenml
```

To update a schedule's cron expression:
```bash
zenml pipeline schedule update <SCHEDULE_NAME_OR_ID> --cron-expression='0 4 * * *'
```

#### Pausing and resuming a scheduled pipeline

You can temporarily pause a scheduled pipeline without deleting it using the deactivate command. This sets the CronJob's `suspend` field to `true`, preventing any new executions while preserving the CronJob resource:

```bash
# Pause the schedule (sets suspend=true on the CronJob)
zenml pipeline schedule deactivate <SCHEDULE_NAME_OR_ID>

# Resume the schedule (sets suspend=false on the CronJob)
zenml pipeline schedule activate <SCHEDULE_NAME_OR_ID>
```

You can verify the suspend status using kubectl:
```shell
kubectl get cronjob <cronjob-name> -n zenml -o jsonpath='{.spec.suspend}'
```

#### Deleting a scheduled pipeline

When you no longer need a scheduled pipeline, you can delete the schedule. By default, deletion archives the schedule (soft delete), which preserves references in historical pipeline runs:

```bash
# Archive the schedule (soft delete - default)
# This removes the CronJob from Kubernetes and archives the schedule in ZenML
zenml pipeline schedule delete <SCHEDULE_NAME_OR_ID>

# Permanently delete the schedule (hard delete)
# This removes the CronJob and permanently deletes all schedule references
zenml pipeline schedule delete <SCHEDULE_NAME_OR_ID> --hard
```

#### Troubleshooting

If your scheduled pipeline isn't running as expected:

1. Verify the CronJob exists and has the correct schedule:
```shell
kubectl get cronjob <cronjob-name> -n zenml
```

2. Check the CronJob's recent events and status:
```shell
kubectl describe cronjob <cronjob-name> -n zenml
```

3. Look at logs from recent job executions:
```shell
kubectl logs job/<job-name> -n zenml
```

Common issues include incorrect cron expressions, insufficient permissions for the service account, or resource constraints.

For a tutorial on how to work with schedules in ZenML, check out our ['Managing
Scheduled
Pipelines'](https://docs.zenml.io/user-guides/tutorial/managing-scheduled-pipelines)
docs page.

## Stopping runs

You can stop a run from the dashboard or with `zenml pipeline runs stop <RUN_NAME_OR_ID>`. A graceful stop (`--graceful`) can later be escalated to an immediate stop, and an immediate stop can be retried if it failed.

For a **graceful stop**, ZenML marks the pipeline run as `STOPPING`. The orchestrator pod notices the stop request and stops launching new steps. Steps that have the [step heartbeat](https://docs.zenml.io/concepts/steps_and_pipelines/advanced_features#step-heartbeat) enabled get interrupted by it, while other steps are allowed to finish.

For an **immediate stop**, ZenML deletes the Kubernetes jobs that are still running:

1. For dynamic pipelines, ZenML deletes the orchestrator job first. Dynamic pipeline steps run inside the orchestrator pod unless they run in an isolated runtime, so this also stops them, and nothing can launch new step jobs afterwards. The orchestrator pod of a static pipeline doesn't run any steps and stops by itself.
2. ZenML deletes the job of every step that is still running, including those of child pipeline runs.
3. ZenML marks the run and all its unfinished steps as stopped, since the deleted pods can't report their final status anymore.
4. ZenML deletes any step job that got created while it was cleaning up.

Kubernetes gives the deleted pods `pod_stop_grace_period` seconds to shut down before it kills them. Child pipeline runs of a dynamic pipeline share the orchestrator pod of their parent, so stopping a child run immediately only deletes its isolated step jobs.

Runs that failed in the `STOP_ON_FAILURE` or `CONTINUE_ON_FAILURE` execution mode can be stopped while some of their steps are still running. They keep their `FAILED` status.

## Best practices for highly parallel pipelines

If you're trying to run pipelines with multiple parallel steps, there are some configuration options that you can tweak to ensure the best possible performance:
- Ensure you enable [retries for your steps](../../how-to/steps-pipelines/advanced_features.md#automatic-step-retries) in case something doesn't work
- Add a `backoff_limit_margin` to deal with unexpected Kubernetes evictions/preemptions
- Limit the amount of maximum parallel steps using the `max_parallelism` setting
- Disable streaming step logs using the `stream_step_logs` setting. All steps will have their logs tracked individually, so streaming them to the orchestrator pod is often unnecessary and can slow things down if your steps are logging a lot.

<figure><img src="https://static.scarf.sh/a.png?x-pxid=f0b4f458-0a54-4fcd-aa95-d5ee424815bc" alt="ZenML Scarf"><figcaption></figcaption></figure>
