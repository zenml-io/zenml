---
description: Deploying models to Amazon SageMaker real-time endpoints.
---

# SageMaker

The SageMaker Model Deployer deploys models to [Amazon SageMaker real-time inference endpoints](https://docs.aws.amazon.com/sagemaker/latest/dg/realtime-endpoints.html). Each deployment runs a serving container image on managed instances and loads the model from a `model.tar.gz` archive in S3.

## When to use it?

You should use the SageMaker Model Deployer:

* if your infrastructure runs on AWS and you want to serve models on managed SageMaker instances.
* if you want to serve models with the prebuilt SageMaker serving images, such as the scikit-learn image or the Hugging Face inference images.
* if you want to deploy models from the MLflow model registry to SageMaker.

## How to deploy it?

The SageMaker Model Deployer flavor is provided by the AWS ZenML integration:

```bash
zenml integration install aws -y
```

Register the model deployer with the IAM role that SageMaker uses to run the endpoints:

```bash
zenml model-deployer register <MODEL_DEPLOYER_NAME> --flavor=sagemaker \
    --role=<SAGEMAKER_EXECUTION_ROLE_ARN> \
    --bucket=<S3_BUCKET_NAME>
```

* `role` is the IAM role ARN that SageMaker assumes to pull the serving image and the model archive.
* `bucket` is the S3 bucket where the packaging steps upload model archives. If you leave it out, the default SageMaker bucket `sagemaker-{region}-{aws-account-id}` is used.
* `instance_type` and `initial_instance_count` are the defaults for deployments that don't set them in their service config. They default to `ml.m5.large` and `1`.

You can override `instance_type` and `initial_instance_count` for a pipeline or step through settings:

```python
from zenml.integrations.aws.flavors import SagemakerModelDeployerSettings

@pipeline(
    settings={
        "model_deployer": SagemakerModelDeployerSettings(
            instance_type="ml.t2.medium"
        )
    }
)
def sagemaker_deployment_pipeline():
    ...
```

The model deployer authenticates with AWS through an [AWS Service Connector](https://docs.zenml.io/how-to/infrastructure-deployment/auth-management/aws-service-connector). Link one to the model deployer, or the default AWS credentials of the environment are used:

```bash
zenml model-deployer connect <MODEL_DEPLOYER_NAME> --connector <AWS_CONNECTOR_NAME>
```

Then add the model deployer to your stack:

```bash
zenml stack update <STACK_NAME> --model-deployer=<MODEL_DEPLOYER_NAME>
```

## How to use it

Use the `sagemaker_model_deployer_step` to deploy a model. It takes a `SagemakerServiceConfig` and optionally the model archive URI and serving image URI, which override the values of the service config. Within the `SagemakerServiceConfig` you can configure:

* `model_name`: the name of the model in ZenML.
* `image_uri`: the URI of the serving container image.
* `model_data_url`: the S3 URI of the `model.tar.gz` archive.
* `instance_type`: the instance type of the endpoint instances, for example `ml.m5.large`. Defaults to the setting of the model deployer.
* `initial_instance_count`: the number of endpoint instances. Defaults to the setting of the model deployer.
* `environment`: environment variables of the serving container.

Every deployment is a separate model server with its own SageMaker model and endpoint configuration. By default, each model server gets its own endpoint, and the model servers of earlier deployments keep running. Deploying an existing configuration again returns its existing model server.

With `continuous_deployment_mode=True`, all model servers of a pipeline step share one endpoint. Its name consists of the `zenml-` prefix, the model name and a hash of the project, pipeline and step, so the prediction URL stays the same across deployments. Every deployment creates a new model server and switches the endpoint to it without downtime. The model servers it replaces become inactive and stay as history.

### Deploying a scikit-learn model

The `sagemaker_sklearn_packager_step` packages a scikit-learn model for the [SageMaker scikit-learn image](https://docs.aws.amazon.com/sagemaker/latest/dg/sklearn.html), uploads the archive to S3 and returns the archive URI, the matching image URI, the environment variables the image requires and the JSON schemas of the request and response bodies:

```python
from zenml import pipeline
from zenml.config import DockerSettings
from zenml.integrations.aws.services import SagemakerServiceConfig
from zenml.integrations.aws.steps import (
    sagemaker_model_deployer_step,
    sagemaker_sklearn_packager_step,
)
from zenml.integrations.constants import AWS, SKLEARN

docker_settings = DockerSettings(required_integrations=[AWS, SKLEARN])


@pipeline(settings={"docker": docker_settings})
def sagemaker_deployment_pipeline():
    model = train_model()
    model_data_url, image_uri, environment, input_schema, output_schema = (
        sagemaker_sklearn_packager_step(model)
    )
    sagemaker_model_deployer_step(
        service_config=SagemakerServiceConfig(model_name="my-model"),
        model_data_url=model_data_url,
        image_uri=image_uri,
        environment=environment,
        input_schema=input_schema,
        output_schema=output_schema,
    )
```

The endpoint accepts a JSON array of feature rows and returns a JSON array of predictions. The input and output schemas are stored on the model server.

Pass the ID of the model artifact version as `artifact_version_id` to link the deployment to it in the ZenML dashboard.

{% hint style="warning" %}
The SageMaker scikit-learn images only exist for specific scikit-learn versions. The packaging step selects the image that matches the installed scikit-learn version and fails if no such image exists. Train the model with a scikit-learn version for which a SageMaker image exists.
{% endhint %}

### Deploying an XGBoost model

The `sagemaker_xgboost_packager_step` packages an XGBoost `Booster` or scikit-learn estimator such as `XGBClassifier` for the [SageMaker XGBoost image](https://docs.aws.amazon.com/sagemaker/latest/dg/xgboost.html). It is used the same way as the scikit-learn packaging step:

```python
from zenml.integrations.aws.steps import sagemaker_xgboost_packager_step

model_data_url, image_uri, environment, input_schema, output_schema = (
    sagemaker_xgboost_packager_step(model)
)
```

The endpoint accepts and returns JSON. Scikit-learn estimators return their `predict` output, a `Booster` returns the raw predictions of the booster. As with scikit-learn, the packaging step fails if no SageMaker image exists for the installed XGBoost version.

### Deploying a model from the MLflow model registry

The `sagemaker_mlflow_packager_step` packages a version of a model in the [MLflow model registry](../model-registries/mlflow.md) of your stack and returns the archive URI, the URI of the MLflow serving image, the environment variables the image requires and the JSON schemas of the request and response bodies:

```python
from zenml import pipeline
from zenml.integrations.aws.services import SagemakerServiceConfig
from zenml.integrations.aws.steps import (
    sagemaker_mlflow_packager_step,
    sagemaker_model_deployer_step,
)


@pipeline
def sagemaker_mlflow_deployment_pipeline():
    model_data_url, image_uri, environment, input_schema, output_schema = (
        sagemaker_mlflow_packager_step(model_name="my-model", model_version="1")
    )
    sagemaker_model_deployer_step(
        service_config=SagemakerServiceConfig(model_name="my-model"),
        model_data_url=model_data_url,
        image_uri=image_uri,
        environment=environment,
        input_schema=input_schema,
        output_schema=output_schema,
    )
```

The schemas are only available if the MLflow model has a column-based signature.

The MLflow serving image must exist in the ECR repository `mlflow-pyfunc` of your AWS account, tagged with your MLflow version. Build and push it with:

```bash
mlflow sagemaker build-and-push-container
```

### Deploying a Hugging Face Hub model

The [Hugging Face inference images](https://huggingface.co/docs/sagemaker/en/reference) load a model directly from the Hugging Face Hub, so no model archive is needed:

```python
from zenml.integrations.aws.services import SagemakerServiceConfig

service_config = SagemakerServiceConfig(
    model_name="distilbert",
    image_uri="<HUGGING_FACE_INFERENCE_IMAGE_URI>",
    instance_type="ml.m5.xlarge",
    environment={
        "HF_MODEL_ID": "distilbert/distilbert-base-uncased-finetuned-sst-2-english",
        "HF_TASK": "text-classification",
    },
)
```

### Deploying an existing model archive

If you already have a `model.tar.gz` archive in S3, pass its URI and the matching serving image directly in the service config:

```python
from zenml.integrations.aws.services import SagemakerServiceConfig

service_config = SagemakerServiceConfig(
    model_name="my-model",
    image_uri="<SERVING_IMAGE_URI>",
    model_data_url="s3://my-bucket/my-model/model.tar.gz",
)
```

### Running inference

Load the deployed service and call `predict(...)`. Requests to SageMaker endpoints are authenticated with the credentials of the model deployer:

```python
from zenml.integrations.aws.model_deployers import SagemakerModelDeployer

model_deployer = SagemakerModelDeployer.get_active_model_deployer()
service = model_deployer.find_model_server(model_name="my-model", running=True)[0]
prediction = service.predict([[1.0, 2.0, 3.0]])
```

Starting a model server switches its endpoint to it, or creates the endpoint if it does not exist. For a shared endpoint, this rolls the endpoint back to an earlier deployment. Stopping the model server that the endpoint uses deletes the endpoint, and stopping any other model server of the endpoint changes nothing. Deleting a model server also removes its SageMaker model and endpoint configuration. The endpoint logs are read from CloudWatch:

```bash
zenml model-deployer models logs <MODEL_SERVER_ID>
```

For more information and a full list of configurable attributes of the SageMaker Model Deployer, check out the [SDK Docs](https://sdkdocs.zenml.io/latest/integration_code_docs/integrations-aws.html).

## Required IAM Permissions

Two identities need permissions: the execution role that SageMaker assumes, and the credentials that the model deployer uses.

### Execution Role Permissions (for SageMaker endpoints)

Attach this policy to the role that you pass as `role`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "s3:GetObject",
      "Resource": "arn:aws:s3:::your-model-archive-bucket/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::your-model-archive-bucket"
    },
    {
      "Effect": "Allow",
      "Action": [
        "ecr:GetAuthorizationToken",
        "ecr:BatchCheckLayerAvailability",
        "ecr:GetDownloadUrlForLayer",
        "ecr:BatchGetImage"
      ],
      "Resource": "*"
    },
    {
      "Effect": "Allow",
      "Action": [
        "logs:CreateLogGroup",
        "logs:CreateLogStream",
        "logs:DescribeLogStreams",
        "logs:PutLogEvents",
        "cloudwatch:PutMetricData"
      ],
      "Resource": "*"
    }
  ]
}
```

The trust policy of the role must allow `sagemaker.amazonaws.com` to assume it.

### Client Permissions (for model deployer usage)

Attach this policy to the identity of the linked AWS Service Connector, or to the default AWS credentials of the environment if no connector is linked:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "sagemaker:CreateModel",
        "sagemaker:DescribeModel",
        "sagemaker:DeleteModel",
        "sagemaker:CreateEndpointConfig",
        "sagemaker:DescribeEndpointConfig",
        "sagemaker:DeleteEndpointConfig",
        "sagemaker:CreateEndpoint",
        "sagemaker:DescribeEndpoint",
        "sagemaker:UpdateEndpoint",
        "sagemaker:DeleteEndpoint",
        "sagemaker:InvokeEndpoint"
      ],
      "Resource": "*"
    },
    {
      "Effect": "Allow",
      "Action": "iam:PassRole",
      "Resource": "arn:aws:iam::ACCOUNT-ID:role/EXECUTION-ROLE-NAME",
      "Condition": {
        "StringEquals": {
          "iam:PassedToService": "sagemaker.amazonaws.com"
        }
      }
    },
    {
      "Effect": "Allow",
      "Action": [
        "s3:PutObject",
        "s3:AbortMultipartUpload"
      ],
      "Resource": "arn:aws:s3:::your-model-archive-bucket/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::your-model-archive-bucket"
    },
    {
      "Effect": "Allow",
      "Action": "logs:FilterLogEvents",
      "Resource": "arn:aws:logs:REGION:ACCOUNT-ID:log-group:/aws/sagemaker/Endpoints/*"
    },
    {
      "Effect": "Allow",
      "Action": "ecr:DescribeRepositories",
      "Resource": "*"
    }
  ]
}
```

* The S3 permissions are only needed for the packaging steps. If you don't configure a `bucket` and the default SageMaker bucket does not exist yet, `s3:CreateBucket` is needed as well.
* `ecr:DescribeRepositories` is only needed for the MLflow packaging step.

Replace `REGION`, `ACCOUNT-ID`, `EXECUTION-ROLE-NAME` and `your-model-archive-bucket` with your actual values.
