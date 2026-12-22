import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Search UCSB Classes | SeatWatch",
  description: "Search cached UCSB course sections and live seat counts.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
