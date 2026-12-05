const { ethers } = require("hardhat");

async function main() {
  const [deployer] = await ethers.getSigners();
  console.log("Deploying Ticketing contract with:", deployer.address);

  const Ticketing = await ethers.getContractFactory("Ticketing");
  const ticketing = await Ticketing.deploy();
  await ticketing.waitForDeployment();

  console.log("Ticketing contract deployed to:", await ticketing.getAddress());
  console.log("The deploying wallet is the organizer.");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
