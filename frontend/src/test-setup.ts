import "@testing-library/jest-dom/vitest";
import { configure } from "@testing-library/react";

// The review tests type into many fields; a loaded CI runner needs more than the defaults.
configure({ asyncUtilTimeout: 5000 });
