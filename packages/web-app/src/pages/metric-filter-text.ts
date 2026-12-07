// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { PropertyFilterProps } from "@cloudscape-design/components/property-filter";
import type { AppTranslate } from "../i18n/LocaleProvider";
import type { AppMessage } from "../i18n/appMessages";

const PROPERTY_PHRASE: Readonly<Record<string, AppMessage>> = {
  "=": "{property} is “{value}”",
  "!=": "{property} is not “{value}”",
  ":": "{property} contains “{value}”",
  "!:": "{property} does not contain “{value}”",
};

export function describeFilter(
  tokens: readonly PropertyFilterProps.Token[],
  properties: ReadonlyArray<
    Pick<PropertyFilterProps.FilteringProperty, "key" | "propertyLabel">
  >,
  t: AppTranslate,
  operation?: PropertyFilterProps.JoinOperation,
): string {
  return tokens
    .map(({ propertyKey, operator, value }) => {
      const text = String(value ?? "");
      if (propertyKey === undefined)
        return operator === "!:"
          ? t("no field contains “{value}”", { value: text })
          : t("any field contains “{value}”", { value: text });
      const property =
        properties.find((p) => p.key === propertyKey)?.propertyLabel ??
        propertyKey;
      const phrase = PROPERTY_PHRASE[operator];
      return phrase
        ? t(phrase, { property, value: text })
        : `${property} ${operator} ${text}`;
    })
    .join(
      operation === "or" ? t(" or ") : operation === "and" ? t(" and ") : ", ",
    );
}
