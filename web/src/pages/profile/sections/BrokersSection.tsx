import { useState } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { formatNumber } from "@/lib/utils";
import type { UserProfile } from "@/types";
import { CardSaveButton } from "../shared/CardSaveButton";
import { Field } from "../shared/Field";
import { SecretInput } from "../shared/SecretInput";

interface SectionProps {
  profile: UserProfile;
  updateProfile: (updates: Partial<UserProfile>) => Promise<UserProfile>;
  updating: boolean;
}

export function BrokersSection({ profile, updateProfile, updating }: SectionProps) {
  const [t212, setT212] = useState({
    t212_id_key: profile.t212_id_key,
    t212_private_key: profile.t212_private_key,
    pie_id: profile.pie_id != null ? String(profile.pie_id) : "",
    t212_non_czk_cash: profile.t212_non_czk_cash != null ? String(profile.t212_non_czk_cash) : "",
    t212_deposit_account: profile.t212_deposit_account ?? "",
    t212_deposit_vs: profile.t212_deposit_vs ?? "",
  });

  const [coinmate, setCoinmate] = useState({
    coinmate_client_id: profile.coinmate_client_id != null ? String(profile.coinmate_client_id) : "",
    coinmate_public_key: profile.coinmate_public_key,
    coinmate_private_key: profile.coinmate_private_key,
    coinmate_deposit_account: profile.coinmate_deposit_account ?? "",
    coinmate_deposit_vs: profile.coinmate_deposit_vs ?? "",
  });

  const t212HasChanges =
    t212.t212_id_key !== profile.t212_id_key ||
    t212.t212_private_key !== profile.t212_private_key ||
    t212.pie_id !== (profile.pie_id != null ? String(profile.pie_id) : "") ||
    t212.t212_non_czk_cash !== (profile.t212_non_czk_cash != null ? String(profile.t212_non_czk_cash) : "") ||
    t212.t212_deposit_account !== (profile.t212_deposit_account ?? "") ||
    t212.t212_deposit_vs !== (profile.t212_deposit_vs ?? "");

  const coinmateHasChanges =
    coinmate.coinmate_client_id !== (profile.coinmate_client_id != null ? String(profile.coinmate_client_id) : "") ||
    coinmate.coinmate_public_key !== profile.coinmate_public_key ||
    coinmate.coinmate_private_key !== profile.coinmate_private_key ||
    coinmate.coinmate_deposit_account !== (profile.coinmate_deposit_account ?? "") ||
    coinmate.coinmate_deposit_vs !== (profile.coinmate_deposit_vs ?? "");

  const trackedBalances = Object.entries(profile.t212_foreign_cash ?? {});
  const trackedForeignCash =
    profile.t212_foreign_cash == null
      ? "Tracked automatically after the next daily run."
      : trackedBalances.length === 0
        ? "Tracked automatically: no cash in other currencies."
        : `Tracked automatically: ${trackedBalances
            .map(([currency, amount]) => `${formatNumber(Number(amount), 2)}\u00a0${currency}`)
            .join(", ")}`;

  const saveT212 = () =>
    updateProfile({
      t212_id_key: t212.t212_id_key,
      t212_private_key: t212.t212_private_key,
      pie_id: t212.pie_id !== "" ? Number(t212.pie_id) : null,
      // Empty means "track automatically": the API stores an explicit null for this
      // field, whereas a 0 would declare that no foreign cash is held.
      t212_non_czk_cash: t212.t212_non_czk_cash !== "" ? Number(t212.t212_non_czk_cash) : null,
      t212_deposit_account: t212.t212_deposit_account || null,
      t212_deposit_vs: t212.t212_deposit_vs || null,
    } as Partial<UserProfile>);

  const saveCoinmate = () =>
    updateProfile({
      coinmate_client_id: coinmate.coinmate_client_id !== "" ? Number(coinmate.coinmate_client_id) : null,
      coinmate_public_key: coinmate.coinmate_public_key,
      coinmate_private_key: coinmate.coinmate_private_key,
      coinmate_deposit_account: coinmate.coinmate_deposit_account || null,
      coinmate_deposit_vs: coinmate.coinmate_deposit_vs || null,
    } as Partial<UserProfile>);

  return (
    <Card>
      <CardHeader className="-mt-4 border-b bg-primary/5 pt-4">
        <CardTitle className="text-base text-primary">Brokers</CardTitle>
      </CardHeader>
      <CardContent className="pt-4">
        <Tabs defaultValue="trading212">
          <TabsList className="mb-4">
            <TabsTrigger value="trading212">Trading 212</TabsTrigger>
            <TabsTrigger value="coinmate">Coinmate</TabsTrigger>
          </TabsList>

          <TabsContent value="trading212" className="space-y-3">
            <div className="flex items-center gap-3">
              <Switch
                id="trading212_enabled"
                checked={profile.trading212_enabled}
                onCheckedChange={(checked) => updateProfile({ trading212_enabled: checked, ...(!checked && { t212_weight: 0 }) })}
                disabled={updating}
              />
              <Label htmlFor="trading212_enabled" className="text-sm">
                Enable Trading 212 investing
              </Label>
            </div>
            {profile.trading212_enabled && (
              <>
                <Field label="API ID Key">
                  <SecretInput
                    id="t212_id_key"
                    value={t212.t212_id_key}
                    onChange={(v) => setT212((s) => ({ ...s, t212_id_key: v }))}
                    placeholder="t212_id_key"
                  />
                </Field>
                <Field label="Private Key">
                  <SecretInput
                    id="t212_private_key"
                    value={t212.t212_private_key}
                    onChange={(v) => setT212((s) => ({ ...s, t212_private_key: v }))}
                    placeholder="t212_private_key"
                  />
                </Field>
                <Field label="Pie ID (optional)" tooltip="The ID of your Trading 212 pie. Used to fetch instrument weights and calculate investment distribution.">
                  <Input
                    id="pie_id"
                    value={t212.pie_id}
                    onChange={(e) => setT212((s) => ({ ...s, pie_id: e.target.value }))}
                    placeholder="123456"
                  />
                </Field>
                <Field label="Non-CZK Cash Override (in CZK, optional)" tooltip="Cash you hold on Trading 212 in other currencies (e.g. USD or HUF) cannot be spent by orders placed through its API, so it is subtracted before checking whether a run is funded. It is tracked automatically from your Trading 212 transaction history. Leave this empty unless the tracked amount is wrong, for example after exchanging currencies inside the Trading 212 app; a value entered here replaces it.">
                  <Input
                    id="t212_non_czk_cash"
                    type="number"
                    min="0"
                    inputMode="decimal"
                    value={t212.t212_non_czk_cash}
                    onChange={(e) => setT212((s) => ({ ...s, t212_non_czk_cash: e.target.value }))}
                    placeholder="Automatic"
                  />
                  <p className="text-xs text-muted-foreground">{trackedForeignCash}</p>
                </Field>
                <div className="flex items-center gap-2 pt-1">
                  <div className="h-px flex-1 bg-border" />
                  <span className="text-xs font-medium text-muted-foreground">Deposit</span>
                  <div className="h-px flex-1 bg-border" />
                </div>
                <Field label="Deposit Account" tooltip="Czech bank account number for deposits. Used to generate QR payment codes in balance alert emails.">
                  <Input
                    id="t212_deposit_account"
                    value={t212.t212_deposit_account}
                    onChange={(e) => setT212((s) => ({ ...s, t212_deposit_account: e.target.value }))}
                  />
                </Field>
                <Field label="Deposit VS" tooltip="Variable symbol for deposits. Used together with the account number to generate QR payment codes.">
                  <Input
                    id="t212_deposit_vs"
                    value={t212.t212_deposit_vs}
                    onChange={(e) => setT212((s) => ({ ...s, t212_deposit_vs: e.target.value }))}
                  />
                </Field>
                <CardSaveButton onClick={saveT212} disabled={updating || !t212HasChanges} />
              </>
            )}
          </TabsContent>

          <TabsContent value="coinmate" className="space-y-3">
            <div className="flex items-center gap-3">
              <Switch
                id="coinmate_enabled"
                checked={profile.coinmate_enabled}
                onCheckedChange={(checked) => updateProfile({ coinmate_enabled: checked, ...(!checked && { btc_weight: 0 }) })}
                disabled={updating}
              />
              <Label htmlFor="coinmate_enabled" className="text-sm">
                Enable Coinmate investing
              </Label>
            </div>
            {profile.coinmate_enabled && (
              <>
                <Field label="Client ID">
                  <Input
                    id="coinmate_client_id"
                    value={coinmate.coinmate_client_id}
                    onChange={(e) => setCoinmate((s) => ({ ...s, coinmate_client_id: e.target.value }))}
                    placeholder="12345"
                  />
                </Field>
                <Field label="Public Key">
                  <Input
                    id="coinmate_public_key"
                    value={coinmate.coinmate_public_key}
                    onChange={(e) => setCoinmate((s) => ({ ...s, coinmate_public_key: e.target.value }))}
                  />
                </Field>
                <Field label="Private Key">
                  <SecretInput
                    id="coinmate_private_key"
                    value={coinmate.coinmate_private_key}
                    onChange={(v) => setCoinmate((s) => ({ ...s, coinmate_private_key: v }))}
                  />
                </Field>
                <div className="flex items-center gap-2 pt-1">
                  <div className="h-px flex-1 bg-border" />
                  <span className="text-xs font-medium text-muted-foreground">Deposit</span>
                  <div className="h-px flex-1 bg-border" />
                </div>
                <Field label="Deposit Account" tooltip="Czech bank account number for deposits. Used to generate QR payment codes in balance alert emails.">
                  <Input
                    id="coinmate_deposit_account"
                    value={coinmate.coinmate_deposit_account}
                    onChange={(e) => setCoinmate((s) => ({ ...s, coinmate_deposit_account: e.target.value }))}
                  />
                </Field>
                <Field label="Deposit VS" tooltip="Variable symbol for deposits. Used together with the account number to generate QR payment codes.">
                  <Input
                    id="coinmate_deposit_vs"
                    value={coinmate.coinmate_deposit_vs}
                    onChange={(e) => setCoinmate((s) => ({ ...s, coinmate_deposit_vs: e.target.value }))}
                  />
                </Field>
                <CardSaveButton onClick={saveCoinmate} disabled={updating || !coinmateHasChanges} />
              </>
            )}
          </TabsContent>
        </Tabs>
      </CardContent>
    </Card>
  );
}
