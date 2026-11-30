import type { Metadata } from "next";
import { PremiumPage } from "@/components/premium/PremiumPage";

export const metadata: Metadata = { title: "Premium · Aventra", robots: { index: false } };

export default function Premium() {
  return <PremiumPage />;
}
