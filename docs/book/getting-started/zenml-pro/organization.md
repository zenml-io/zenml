---
description: Manage organizations in ZenML
icon: building
---

{% hint style="warning" %}
This is an older version of the ZenML documentation. To read and view the latest version please [visit this up-to-date URL](https://docs.zenml.io).
{% endhint %}


# Organizations

ZenML Pro arranges various aspects of your work experience around the concept of an **Organization**. This is the top-most level structure within the ZenML Cloud environment. Generally, an organization contains a group of users and one or more [workspaces](workspaces.md).

## Inviting Team Members to Your Organization

Inviting users to your organization to work on the organization's workspaces is easy. Simply select **Invite** on the **People** page under **Settings** > **Organization**, and give them an initial Role. The user will be sent an invitation email. If a user is part of an organization, they can utilize their login on all workspaces they have authority to access.

![Image showing invite flow](.gitbook/assets/add_org_members.png)

## Trusted domains

ZenML Pro can optionally associate trusted email domains with your organization. That setting affects user discovery when inviting people and how some organization invitations behave with SSO. See [Trusted domains](trusted-domains.md).

If your organization runs on ZenML-managed ZenML Pro, trusted domains are maintained by ZenML operators. To request or change trusted domains, [contact ZenML support](https://zenml.io/slack) or your account contact.

If you self-host the ZenML Pro control plane, super-user administrators configure trusted domains through the API as described in [Trusted domains](trusted-domains.md).

## Manage Organization settings like billing and roles

The billing information for your workspaces is managed on the organization level, among other settings like the people in your organization and the roles they have. Select **Settings** at the foot of the rail; organization pages are under **Organization** (General, People, Access, Teams, Roles, Service accounts, Bots, Environments, Connections, Trusted domains, Announcements, Navigation, Billing).

![Image showing the organization settings page](.gitbook/assets/org_settings.png)

## Other operations involving organizations

There are a lot of other operations involving Organizations that you can perform directly through the API. You can find more information about the API by visiting [https://cloudapi.zenml.io/](https://cloudapi.zenml.io/).

![Image showing the Swagger docs](.gitbook/assets/cloudapi_swagger.png)

<figure><img src="https://static.scarf.sh/a.png?x-pxid=f0b4f458-0a54-4fcd-aa95-d5ee424815bc" alt="ZenML Scarf"><figcaption></figcaption></figure>
