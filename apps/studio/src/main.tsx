import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./app/App";

const container = document.getElementById("root");
if (!container) throw new Error("Mini Hivo Studio could not find its #root element.");

createRoot(container).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
